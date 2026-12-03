"""MODEL-577: the derived-recompute reader for hardware-fit facts.

A recompute checks a derived fact from in-repo data only. It is never a second
reading of a page fact, and it never applies to a fact whose inputs are not
in-repo data. Fixtures are synthetic: no card, copy or value from real data.
"""

from __future__ import annotations

import os
from dataclasses import replace
from datetime import UTC, date, datetime
from pathlib import Path

import pytest
import yaml

from decision import derived_recompute as dr
from decision import registry
from decision import verify as v
from decision.model import (
    DETERMINISTIC,
    SourceRef,
    TargetRef,
    VerificationActor,
    value_hash,
    verification_row_counts,
)
from decision.hardware import FORMULA
from decision.snapshot import SnapshotInputs, _Compiler
from decision.sources import CopyStore

TODAY = date(2026, 12, 3)
COLLECTOR = VerificationActor(agent="collector", model_family="openai", method="m@1")
ESTIMATE = "modelspec-estimate-hardware-fit"
PAGE = "lab-model-page"
SUBJECT = "lab/open-model"
PARAMETERS = 1_000_000_000
QUANT_BYTES = str(dict(sorted({"bf16": 2.0, "fp16": 2.0, "fp8": 1.0, "int4": 0.5, "int8": 1.0,
                               "q4": 0.5, "q5": 0.625, "q6": 0.75}.items())))

DEVICES = {
    "small": {"memory": {"capacity_gb": 0.5}},
    "large": {"memory": {"capacity_gb": 32}},
    "pooled": {"memory": {"capacity_gb": 44}, "single_device_fit": False,
               "single_device_fit_reason": "not one memory pool"},
}


def _sources_yaml() -> list[dict]:
    return [
        {"id": ESTIMATE, "url": "https://example.com/estimate/hardware.py", "fetch": "http",
         "normaliser": "text-default", "kind": "modelspec_estimate", "publisher": "modelspec",
         "cited_regions": [{"id": "method", "locator": {"kind": "page", "value": ""}}]},
        {"id": PAGE, "url": "https://example.com/lab/model", "fetch": "http",
         "normaliser": "html-default", "kind": "provider_documentation",
         "cited_regions": [{"id": "page", "locator": {"kind": "page", "value": ""}}]},
    ]


def _write_repo(root: Path, *, openness: str = "open_weights", parameters: int = PARAMETERS,
                derivation_parameters: int | None = PARAMETERS,
                quant_bytes: str = QUANT_BYTES) -> str:
    (root / "hardware").mkdir(parents=True)
    (root / "hardware" / "_schema.yaml").write_text("{}\n")
    for device_id, body in DEVICES.items():
        (root / "hardware" / f"{device_id}.yaml").write_text(
            yaml.safe_dump({"id": device_id, **body}))
    (root / "registry").mkdir()
    (root / "registry" / "sources.yaml").write_text(
        yaml.safe_dump({"schema_version": 1, "sources": _sources_yaml()}))
    manifest = dr.hardware_registry_hash(root)
    derivation = {
        "method": dr.DERIVATION_METHOD,
        "formula": FORMULA,
        "inputs": {
            "weights_openness": openness,
            "parameters_total": derivation_parameters,
            "working_allowance": 0.25,
            "quant_bytes": quant_bytes,
            "has_device_unknowns": "true" if openness == "open_weights" else "false",
            "model_snapshot_ref": "sha256:" + "a" * 64,
            "hardware_registry_sha256": manifest,
            "hardware_device_count": len(DEVICES),
        },
    }
    estimate = [{"source_id": ESTIMATE, "snapshot_ref": manifest, "cited_regions": ["method"]}]
    page = [{"source_id": PAGE, "snapshot_ref": "sha256:" + "b" * 64, "cited_regions": ["page"]}]
    fits = ["large"] if openness == "open_weights" else []
    indeterminate = ["pooled"] if openness == "open_weights" else []
    facts = [
        {"facet": "model.weights_openness", "value": openness, "state": "known",
         "sources": page},
        {"facet": "model.fits_hardware", "value": fits, "state": "known",
         "sources": estimate, "derivation": derivation},
        {"facet": "model.hardware_fit_indeterminate", "value": indeterminate,
         "state": "known", "sources": estimate, "derivation": derivation},
    ]
    if openness == "open_weights":
        facts.insert(1, {"facet": "model.parameters_total", "value": parameters,
                         "state": "known", "sources": page})
    card = root / "models" / f"{SUBJECT}.md"
    card.parent.mkdir(parents=True)
    card.write_text("---\n" + yaml.safe_dump({"model_id": SUBJECT, "facts": facts}) + "---\n")
    return manifest


def _regions(root: Path, tmp_path: Path, *, data_root: Path | None = None) -> v.StoredRegions:
    return v.StoredRegions(
        CopyStore(tmp_path / "empty-store"), v.load_sources(root / "registry" / "sources.yaml"),
        data_root=root if data_root is None else data_root,
    )


def _claim(facet: str, value, source_id: str, snapshot_ref: str, region: str) -> v.Claim:
    return v.Claim(
        target=TargetRef(kind="fact", id=f"{SUBJECT}#{facet}"),
        subject=SUBJECT,
        names=(SUBJECT, "open-model"),
        field=facet,
        value=value,
        collector=COLLECTOR,
        sources=(SourceRef(source_id=source_id, snapshot_ref=snapshot_ref,
                           cited_regions=[region]),),
    )


@pytest.fixture
def repo(tmp_path: Path) -> tuple[Path, str]:
    root = tmp_path / "data"
    return root, _write_repo(root)


def test_a_derived_fact_on_in_repo_inputs_is_recomputed(repo, tmp_path) -> None:
    root, manifest = repo
    regions = _regions(root, tmp_path)
    for facet, value in (("model.fits_hardware", ["large"]),
                         ("model.hardware_fit_indeterminate", ["pooled"])):
        result = v.verify(_claim(facet, value, ESTIMATE, manifest, "method"), regions, [],
                          today=TODAY)
        assert result.outcome == "verified", result.reason
        assert result.verification.verifier == dr.RECOMPUTE
        assert result.verification.verifier.model_family == DETERMINISTIC
        assert verification_row_counts(result.verification.model_dump(mode="json"), retire=True)


def test_a_wrong_derived_value_is_a_mismatch(repo, tmp_path) -> None:
    root, manifest = repo
    result = v.verify(_claim("model.fits_hardware", ["large", "small"], ESTIMATE, manifest,
                             "method"), _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "mismatch"
    assert [d.field for d in result.diffs] == ["value"]


def test_closed_weights_recompute_to_no_device(tmp_path) -> None:
    root = tmp_path / "data"
    manifest = _write_repo(root, openness="closed_weights", derivation_parameters=None)
    result = v.verify(_claim("model.fits_hardware", [], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "verified", result.reason


@pytest.mark.parametrize("facet,value", [
    ("model.parameters_total", PARAMETERS),
    ("model.weights_openness", "open_weights"),
])
def test_a_recompute_is_refused_as_a_reading_of_a_page_fact(repo, tmp_path, facet, value) -> None:
    root, manifest = repo
    with pytest.raises(dr.RecomputeRefusedError, match="never a reading of a page fact"):
        dr.recompute(root, subject=SUBJECT, facet=facet,
                     sources=[(ESTIMATE, manifest)], source_kind=lambda _: dr.SOURCE_KIND)
    # Through verify: the page fact is read from its page or not at all, never recomputed.
    result = v.verify(_claim(facet, value, PAGE, "sha256:" + "b" * 64, "page"),
                      _regions(root, tmp_path), v.deterministic_extractors(), today=TODAY)
    assert result.outcome != "verified"
    assert result.verification is None or result.verification.verifier != dr.RECOMPUTE


@pytest.mark.parametrize("facet", ["model.parameters_total", "model.weights_openness",
                                   "model.context_window"])
def test_a_recompute_row_never_counts_as_a_page_facts_second_key(facet) -> None:
    row = {
        "target": {"kind": "fact", "id": f"{SUBJECT}#{facet}", "value_hash": "sha256:" + "c" * 64},
        "collector": COLLECTOR.model_dump(),
        "verifier": dr.RECOMPUTE.model_dump(),
        "method": dr.RECOMPUTE_METHOD,
        "outcome": "verified",
        "date": TODAY.isoformat(),
    }
    assert not verification_row_counts(row, retire=True)
    assert not verification_row_counts(row, retire=False)
    assert not dr.counts_for(dr.RECOMPUTE_METHOD, row["target"]["id"])
    derived = {**row, "target": {**row["target"], "id": f"{SUBJECT}#model.fits_hardware"}}
    assert verification_row_counts(derived, retire=True)
    assert dr.counts_for(dr.RECOMPUTE_METHOD, derived["target"]["id"])


def test_a_derived_fact_citing_a_page_is_refused(repo, tmp_path) -> None:
    root, _ = repo
    result = v.verify(_claim("model.fits_hardware", ["large"], PAGE, "sha256:" + "b" * 64,
                             "page"), _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "derived recompute refused" in result.reason
    assert result.verification is None


def test_a_snapshot_that_is_not_the_in_repo_registry_is_refused(repo, tmp_path) -> None:
    root, _ = repo
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, "sha256:" + "d" * 64,
                             "method"), _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "not the in-repo hardware registry" in result.reason


def test_a_changed_device_file_unbinds_the_derivation(repo, tmp_path) -> None:
    root, manifest = repo
    (root / "hardware" / "large.yaml").write_text(
        yaml.safe_dump({"id": "large", "memory": {"capacity_gb": 0.5}}))
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"


def test_no_data_root_means_no_recompute(repo, tmp_path) -> None:
    root, manifest = repo
    regions = v.StoredRegions(CopyStore(tmp_path / "empty-store"),
                              v.load_sources(root / "registry" / "sources.yaml"))
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      regions, [], today=TODAY)
    assert result.outcome == "skipped"
    assert "in-repo data" in result.reason


def test_a_parameter_input_that_is_not_the_cards_value_is_refused(tmp_path) -> None:
    root = tmp_path / "data"
    manifest = _write_repo(root, derivation_parameters=PARAMETERS + 1)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "parameters_total is not the card's" in result.reason


def test_the_derivations_snapshot_ref_is_provenance_not_a_copy_read(repo, tmp_path) -> None:
    # The derivation's model_snapshot_ref names a copy the empty store does not hold,
    # and the parameter fact cites another copy: the recompute still binds on in-repo values.
    root, manifest = repo
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "verified"
    assert not any((tmp_path / "empty-store").glob("**/*"))


def test_a_closed_weights_derivation_naming_a_parameter_count_is_refused(tmp_path) -> None:
    root = tmp_path / "data"
    manifest = _write_repo(root, openness="closed_weights")
    result = v.verify(_claim("model.fits_hardware", [], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"


def test_a_derivation_with_other_quantisation_widths_is_refused(tmp_path) -> None:
    root = tmp_path / "data"
    manifest = _write_repo(root, quant_bytes=str({"fp4": 0.25}))
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "quantisation widths" in result.reason


def test_a_claim_whose_target_is_not_its_subject_and_facet_is_refused(repo, tmp_path) -> None:
    root, manifest = repo
    claim = _claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method")
    lying = replace(claim, target=TargetRef(kind="fact", id=f"{SUBJECT}#model.parameters_total"))
    result = v.verify(lying, _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None


def _recompute_row(target_id: str, kind: str = "fact", value=None) -> dict:
    return {
        "target": {"kind": kind, "id": target_id, "value_hash": value_hash(value)},
        "collector": COLLECTOR.model_dump(),
        "verifier": dr.RECOMPUTE.model_dump(),
        "method": dr.RECOMPUTE_METHOD,
        "outcome": "verified",
        "date": TODAY.isoformat(),
    }


def test_a_recompute_row_on_an_evidence_target_never_counts() -> None:
    row = _recompute_row(f"{SUBJECT}#model.fits_hardware", kind="evidence")
    assert not verification_row_counts(row, retire=True)


def test_snapshot_admission_checks_the_facts_own_facet_not_its_id() -> None:
    # A page fact whose id merely ends in a derived facet is not decided by a recompute row.
    rid = f"{SUBJECT}#model.fits_hardware"
    row = _recompute_row(rid, value=PARAMETERS)
    compiler = _Compiler(SnapshotInputs(sources={}, verifications=[row], retire_rsp=True),
                         registry.default(), None, TODAY)
    assert compiler._verdicts("fact", rid, None, PARAMETERS, "model.parameters_total")[0] is None
    assert compiler._verdicts("fact", rid, None, PARAMETERS, "model.fits_hardware")[0] == row


@pytest.mark.parametrize("quant_bytes", ["{'bf16': 'x'}", "{'bf16': None}", "[1, 2]", "not python",
                                         "{'bf16': " + "9" * 400 + "}"])
def test_malformed_quantisation_widths_are_refused_not_raised(tmp_path, quant_bytes) -> None:
    root = tmp_path / "data"
    manifest = _write_repo(root, quant_bytes=quant_bytes)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"


def test_a_card_outside_the_data_repository_is_refused(repo, tmp_path) -> None:
    root, manifest = repo
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    (outside / "card.md").write_text((root / "models" / f"{SUBJECT}.md").read_text())
    for subject in (str(outside / "card"), "../elsewhere/card"):
        with pytest.raises(dr.RecomputeRefusedError, match="no card"):
            dr.card_facts(root, subject)
    link = root / "models" / "lab" / "linked.md"
    link.symlink_to(outside / "card.md")
    with pytest.raises(dr.RecomputeRefusedError, match="no card"):
        dr.card_facts(root, "lab/linked")


def test_a_device_file_outside_the_data_repository_is_refused(repo, tmp_path) -> None:
    root, _ = repo
    target = tmp_path / "device.yaml"
    target.write_text(yaml.safe_dump({"id": "far", "memory": {"capacity_gb": 8}}))
    (root / "hardware" / "far.yaml").symlink_to(target)
    with pytest.raises(dr.RecomputeRefusedError, match="outside the data repository"):
        dr.hardware_registry_hash(root)


@pytest.mark.parametrize("folder", ["models", "hardware"])
def test_a_linked_folder_outside_the_data_repository_is_refused(repo, tmp_path, folder) -> None:
    root, manifest = repo
    moved = tmp_path / f"outside-{folder}"
    (root / folder).rename(moved)
    (root / folder).symlink_to(moved, target_is_directory=True)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None


DEEP = "[" * 3000 + "]" * 3000


def test_each_device_file_is_read_once_for_both_the_hash_and_the_parse(repo, tmp_path,
                                                                        monkeypatch) -> None:
    root, manifest = repo
    opened: list[str] = []
    real_open = os.open

    def counted_open(path, flags, *args, dir_fd=None, **kwargs):
        if dir_fd is not None and str(path).endswith(".yaml"):
            opened.append(str(path))
        return real_open(path, flags, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(dr.os, "open", counted_open)
    monkeypatch.setattr(Path, "read_bytes", lambda self: pytest.fail("read outside one open"))
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "verified", result.reason
    assert sorted(opened) == sorted(f"{device}.yaml" for device in DEVICES)


def _swap_on_open(monkeypatch, name: str, swap) -> None:
    """Run swap once, just before os.open of name in the reader."""
    real_open = os.open
    done: list[bool] = []

    def swapping_open(path, flags, *args, dir_fd=None, **kwargs):
        if not done and Path(path).name == name:
            done.append(True)
            return swap(lambda: real_open(path, flags, *args, dir_fd=dir_fd, **kwargs))
        return real_open(path, flags, *args, dir_fd=dir_fd, **kwargs)

    monkeypatch.setattr(dr.os, "open", swapping_open)


def test_a_device_file_swapped_for_an_outside_link_after_the_check_is_refused(
        repo, tmp_path, monkeypatch) -> None:
    root, manifest = repo
    outside = tmp_path / "outside.yaml"
    outside.write_text(yaml.safe_dump({"id": "large", "memory": {"capacity_gb": 32}}))
    target = root / "hardware" / "large.yaml"

    def swap(do_open):
        target.unlink()
        target.symlink_to(outside)
        return do_open()

    _swap_on_open(monkeypatch, "large.yaml", swap)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "changed while it was read" in result.reason


def test_a_folder_swapped_outside_and_back_during_the_open_is_refused(
        repo, tmp_path, monkeypatch) -> None:
    root, manifest = repo
    outside = tmp_path / "outside-hardware"
    outside.mkdir()
    for path in (root / "hardware").iterdir():
        (outside / path.name).write_bytes(path.read_bytes())
    folder, kept = root / "hardware", root / "hardware-kept"

    def swap(do_open):
        folder.rename(kept)
        folder.symlink_to(outside, target_is_directory=True)
        try:
            return do_open()
        finally:
            folder.unlink()
            kept.rename(folder)

    _swap_on_open(monkeypatch, "hardware", swap)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "changed while it was read" in result.reason


def test_a_card_folder_swapped_outside_and_back_during_the_open_is_refused(
        repo, tmp_path, monkeypatch) -> None:
    root, manifest = repo
    lab = root / "models" / SUBJECT.split("/")[0]
    outside = tmp_path / "outside-lab"
    outside.mkdir()
    for path in lab.iterdir():
        (outside / path.name).write_bytes(path.read_bytes())
    kept = lab.with_name(lab.name + "-kept")

    def swap(do_open):
        lab.rename(kept)
        lab.symlink_to(outside, target_is_directory=True)
        try:
            return do_open()
        finally:
            lab.unlink()
            kept.rename(lab)

    _swap_on_open(monkeypatch, lab.name, swap)
    with pytest.raises(dr.RecomputeRefusedError, match="changed while it was read"):
        dr.card_facts(root, SUBJECT)


@pytest.mark.parametrize("body", [b"---\nmodel_id: \xff\xfe\n---\n", b"---\n- a list\n---\n",
                                  b"---\nmodel_id: lab/open-model\nfacts: [1, 2]\n---\n"])
def test_a_card_that_is_not_utf8_or_not_a_mapping_is_refused(repo, tmp_path, body) -> None:
    root, manifest = repo
    (root / "models" / f"{SUBJECT}.md").write_bytes(body)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None


def test_a_card_swapped_for_an_outside_link_after_the_check_is_refused(
        repo, tmp_path, monkeypatch) -> None:
    root, manifest = repo
    card = root / "models" / f"{SUBJECT}.md"
    outside = tmp_path / "outside-card.md"
    outside.write_text(card.read_text())

    def swap(do_open):
        card.unlink()
        card.symlink_to(outside)
        return do_open()

    _swap_on_open(monkeypatch, card.name, swap)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "changed while it was read" in result.reason


def test_a_stale_claim_is_refused_before_a_malformed_device_file_is_parsed(repo, tmp_path) -> None:
    root, manifest = repo
    (root / "hardware" / "large.yaml").write_text("id: [unclosed\n")
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "not the in-repo hardware registry" in result.reason
    current = dr.hardware_registry_hash(root)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, current, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert "not valid YAML" in result.reason


def test_the_snapshot_hash_and_devices_come_from_the_same_bytes(repo) -> None:
    root, manifest = repo
    snapshot_hash, devices = dr.hardware_snapshot(root)
    assert snapshot_hash == manifest == dr.hardware_registry_hash(root)
    assert devices == dr.hardware_devices(root)
    assert len(devices) == len(DEVICES)


def test_a_card_nested_too_deeply_is_skipped_not_raised(repo, tmp_path) -> None:
    root, manifest = repo
    card = root / "models" / f"{SUBJECT}.md"
    card.write_text("---\nmodel_id: " + DEEP + "\n---\n")
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "nested too deeply" in result.reason


def test_a_device_file_nested_too_deeply_is_skipped_not_raised(repo, tmp_path) -> None:
    root, _ = repo
    (root / "hardware" / "large.yaml").write_text("id: " + DEEP + "\n")
    manifest = dr.hardware_registry_hash(root)
    result = v.verify(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                      _regions(root, tmp_path), [], today=TODAY)
    assert result.outcome == "skipped"
    assert result.verification is None
    assert "nested too deeply" in result.reason


def test_a_run_skips_a_deeply_nested_card_and_goes_on(repo, tmp_path) -> None:
    root, manifest = repo
    other = "lab/deep-model"
    (root / "models" / f"{other}.md").write_text("---\nmodel_id: " + DEEP + "\n---\n")
    directory = tmp_path / "verification"
    queue, log = v.Queue(directory), v.VerificationLog(directory)
    at = datetime(2026, 12, 3, 12, tzinfo=UTC)
    deep = replace(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"),
                   target=TargetRef(kind="fact", id=f"{other}#model.fits_hardware"),
                   subject=other)
    queue.file(deep, at=at)
    queue.file(_claim("model.fits_hardware", ["large"], ESTIMATE, manifest, "method"), at=at)
    report = v.run(queue, log, _regions(root, tmp_path), [], today=TODAY, at=at)
    outcomes = {r.target.id: r.outcome for r in report.results}
    assert outcomes == {f"{other}#model.fits_hardware": "skipped",
                        f"{SUBJECT}#model.fits_hardware": "verified"}


def test_the_script_skips_a_refused_card_and_goes_on(tmp_path) -> None:
    from scripts.model_174_verify_derived import verify_hardware

    root = tmp_path / "data"
    _write_repo(root, openness="closed_weights", derivation_parameters=None)
    other = "lab/deep-model"
    (root / "models" / f"{other}.md").write_text("---\nmodel_id: " + DEEP + "\n---\n")
    (root / "models" / "lab" / "bad-bytes.md").write_bytes(b"---\nmodel_id: \xff\n---\n")
    (root / "models" / "lab" / "a-list.md").write_text("---\n- a list\n---\n")
    (root / "premier").mkdir()
    (root / "premier" / "slice-1.yaml").write_text(
        yaml.safe_dump({"models": [{"model_id": other}, {"model_id": "lab/bad-bytes"},
                                   {"model_id": "lab/a-list"}, {"model_id": SUBJECT}]}))
    directory = tmp_path / "verification"
    skipped: list[str] = []
    count = verify_hardware(CopyStore(tmp_path / "empty-store"), v.VerificationLog(directory),
                            v.Queue(directory), root=root, today=TODAY, skipped=skipped)
    assert skipped == [other, "lab/bad-bytes", "lab/a-list"]
    assert count == 2
