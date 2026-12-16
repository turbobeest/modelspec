"""Assemble the Worker's Python bundle from the repository's own modules.

MODEL-68. The Worker must not hold a second copy of the scorer, so there is no
copy in git: this script materialises generated packages under
`api/worker/src/`, and `.gitignore` keeps those directories out of the tree. CI
runs it before the bundle is built and before the byte-identity test, so the
thing that is deployed and the thing that is tested are produced by the same
step from the same sources.

The generated packages live beside `src/entry.py`, in the source tree Wrangler
walks for a Python Worker. Pywrangler owns `python_modules/`: every deploy
recreates that directory from the dependency lock, so repository code placed
there before a deploy would be deleted. Both locations are on `sys.path` in the
isolate.

The ranker and decision engine are copied byte for byte. Registry YAML is copied
beside the decision package because it is the decision vocabulary at runtime,
and so are the `hardware/` device files, whose names are the device IDs.

* `api/ranking/engine.py` — the profiles, benchmark ranges, normalisation and
  the floors.
* `api/classes.py` — the class vocabulary used by the facet registry.
* `pipeline/ranking.py` — `Candidate`, `score`, `_basis`, `rank_report`.

The ranker imports only the standard library. The decision path also imports
Pydantic and PyYAML, the two packages declared in the Worker's ``pyproject.toml``.
The check below refuses any undeclared dependency before deployment.
"""

from __future__ import annotations

import json
import logging
import traceback
import argparse
import os
import re
import subprocess
import tempfile
import gzip
import base64
import hashlib
import shutil
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[2]
WORKER_ROOT = Path(__file__).resolve().parent
BUNDLE = WORKER_ROOT / "src"

#: repository path -> path inside the bundle. Copied verbatim; if a copy here
#: ever needed an edit, the two implementations would have forked and the
#: byte-identity test would be measuring a fork against itself.
SOURCES = {
    Path("api/__init__.py"): Path("api/__init__.py"),
    Path("api/ranking/__init__.py"): Path("api/ranking/__init__.py"),
    Path("api/ranking/engine.py"): Path("api/ranking/engine.py"),
    Path("api/ranking/report.py"): Path("api/ranking/report.py"),
    Path("api/classes.py"): Path("api/classes.py"),
    Path("pipeline/vocab_synonyms.json"): Path("pipeline/vocab_synonyms.json"),
    Path("decision/__init__.py"): Path("decision/__init__.py"),
    Path("decision/attestation.py"): Path("decision/attestation.py"),
    Path("decision/bands.py"): Path("decision/bands.py"),
    Path("decision/by_model.py"): Path("decision/by_model.py"),
    Path("decision/capability.py"): Path("decision/capability.py"),
    Path("decision/computed.py"): Path("decision/computed.py"),
    Path("decision/compare.py"): Path("decision/compare.py"),
    Path("decision/contract.py"): Path("decision/contract.py"),
    Path("decision/citation.py"): Path("decision/citation.py"),
    Path("decision/coverage.py"): Path("decision/coverage.py"),
    Path("decision/credit.py"): Path("decision/credit.py"),
    Path("decision/engine.py"): Path("decision/engine.py"),
    Path("decision/estate.py"): Path("decision/estate.py"),
    Path("decision/excluded.py"): Path("decision/excluded.py"),
    Path("decision/explain.py"): Path("decision/explain.py"),
    Path("decision/fact_state.py"): Path("decision/fact_state.py"),
    Path("decision/filter.py"): Path("decision/filter.py"),
    Path("decision/hardware.py"): Path("decision/hardware.py"),
    Path("decision/hardware_fit.py"): Path("decision/hardware_fit.py"),
    Path("decision/hardware_math.py"): Path("decision/hardware_math.py"),
    Path("decision/json_stream.py"): Path("decision/json_stream.py"),
    Path("decision/model.py"): Path("decision/model.py"),
    Path("decision/model_comparison.py"): Path("decision/model_comparison.py"),
    Path("decision/next_move.py"): Path("decision/next_move.py"),
    Path("decision/normalise_spec.py"): Path("decision/normalise_spec.py"),
    Path("decision/not_applicable.py"): Path("decision/not_applicable.py"),
    Path("decision/optimise.py"): Path("decision/optimise.py"),
    Path("decision/plans.py"): Path("decision/plans.py"),
    Path("decision/relax.py"): Path("decision/relax.py"),
    Path("decision/reading.py"): Path("decision/reading.py"),
    Path("decision/retention.py"): Path("decision/retention.py"),
    Path("decision/bounded.py"): Path("decision/bounded.py"),
    Path("decision/summary.py"): Path("decision/summary.py"),
    Path("decision/refinements.py"): Path("decision/refinements.py"),
    Path("decision/registry.py"): Path("decision/registry.py"),
    Path("decision/regions.py"): Path("decision/regions.py"),
    Path("decision/recovery.py"): Path("decision/recovery.py"),
    Path("decision/router_config.py"): Path("decision/router_config.py"),
    Path("decision/resolve.py"): Path("decision/resolve.py"),
    Path("decision/savings_receipt.py"): Path("decision/savings_receipt.py"),
    Path("decision/snapshot_loader.py"): Path("decision/snapshot_loader.py"),
    Path("decision/supersession.py"): Path("decision/supersession.py"),
    Path("decision/templates.py"): Path("decision/templates.py"),
    Path("decision/units.py"): Path("decision/units.py"),
    Path("decision/vocabulary.py"): Path("decision/vocabulary.py"),
    Path("decision/wording.py"): Path("decision/wording.py"),
    Path("schema/__init__.py"): Path("schema/__init__.py"),
    Path("schema/applicability.py"): Path("schema/applicability.py"),
    # The decision path needs these shared definitions, not every card section.
    Path("schema/availability.py"): Path("schema/availability.py"),
    Path("schema/benchmark_values.py"): Path("schema/benchmark_values.py"),
    Path("schema/classes.py"): Path("schema/classes.py"),
    Path("schema/enums.py"): Path("schema/enums.py"),
    Path("schema/evidence.py"): Path("schema/evidence.py"),
    Path("schema/excluded.py"): Path("schema/excluded.py"),
    Path("schema/fact_state.py"): Path("schema/fact_state.py"),
    Path("schema/units.py"): Path("schema/units.py"),
    Path("schema/yaml_loader.py"): Path("schema/yaml_loader.py"),
    Path("release_signals/__init__.py"): Path("release_signals/__init__.py"),
    Path("release_signals/contract.py"): Path("release_signals/contract.py"),
    Path("registry/domains.yaml"): Path("registry/domains.yaml"),
    Path("registry/facets.yaml"): Path("registry/facets.yaml"),
    Path("registry/families.yaml"): Path("registry/families.yaml"),
    Path("registry/harnesses.yaml"): Path("registry/harnesses.yaml"),
    Path("registry/providers.yaml"): Path("registry/providers.yaml"),
    Path("registry/refinements.yaml"): Path("registry/refinements.yaml"),
    Path("registry/sources.yaml"): Path("registry/sources.yaml"),
    Path("registry/source-retention.json"): Path("registry/source-retention.json"),
    Path("registry/templates.yaml"): Path("registry/templates.yaml"),
    # The device IDs `estate.devices` is checked against are these files' stems
    # (registry `values_from: hardware`). Without them the isolate knew no device
    # and refused every one the page offers (MODEL-203).
    **{
        Path("hardware") / path.name: Path("hardware") / path.name
        for path in sorted((REPO_ROOT / "hardware").glob("*.yaml"))
        if not path.name.startswith("_")
    },
}

GENERATED_ROOTS = {target.parts[0] for target in SOURCES.values()}

#: What the bundle is allowed to need. `schema`, `pydantic` and `yaml` are the
#: ones that would actually show up, and none of them exist in the isolate.
ALLOWED_TOP_LEVEL = {
    "annotated_types",
    "api",
    "cython_runtime",
    "decision",
    "pydantic",
    "pydantic_core",
    "pipeline",
    "release_signals",
    "schema",
    "typing_extensions",
    "typing_inspection",
    "yaml",
}


def build(
    destination: Path | None = None,
    *,
    data_dir: Path | None = None,
    private: bool = False,
    catalogue_out: Path | None = None,
    catalogue_version: str | None = None,
    skip_bundled_data: bool = False,
) -> Path:
    """Write the bundle and return its root. Idempotent. ``private`` (``--private-data``) says
    ``data_dir`` is the private data, so its exports apply MODEL-491's counting rule; a public
    ``--data-dir`` build (a synthetic bundle, ``--data-dir .``) leaves it off."""
    out = destination or BUNDLE
    if destination is not None and out.exists():
        shutil.rmtree(out)
    elif destination is None:
        # Keep the hand-written Worker modules in src/. Only these top-level
        # paths belong to the generator, and clearing them removes files that
        # disappeared from SOURCES on a later run.
        for name in GENERATED_ROOTS:
            generated = out / name
            if generated.is_dir():
                shutil.rmtree(generated)
            elif generated.exists():
                generated.unlink()
    sources = {s: t for s, t in SOURCES.items() if s.parts[0] != "hardware"}
    data_root = data_dir or REPO_ROOT
    sources.update({Path("hardware") / p.name: Path("hardware") / p.name
                    for p in sorted((data_root / "hardware").glob("*.yaml"))
                    if not p.name.startswith("_")})
    private_files = {Path("registry") / (name + ".yaml")
                     for name in ("harnesses", "providers", "sources")}
    for source, target in sources.items():
        dest = out / target
        dest.parent.mkdir(parents=True, exist_ok=True)
        source_root = (data_root if source in private_files or source.parts[0] == "hardware"
                       else REPO_ROOT)
        shutil.copyfile(source_root / source, dest)
    write_tier_policy(out)
    write_sandbox_data(out)
    embedded = out / "bundled_data.py"
    embedded.unlink(missing_ok=True)
    if data_dir is not None and (not skip_bundled_data or catalogue_out is not None):
        if catalogue_out is None and catalogue_version is None and not skip_bundled_data:
            bundle_data(out, data_dir, private=private)
        else:
            bundle_data(
                out,
                data_dir,
                private=private,
                catalogue_out=catalogue_out,
                catalogue_version=catalogue_version,
                skip_bundled_data=skip_bundled_data,
            )
    return out


def write_tier_policy(out: Path) -> None:
    """Embed `tiers.json` as a module. A Worker text var is capped at 5.1 kB.

    The isolate has no filesystem copy of the table, and since Pricing v2 the
    compact JSON is over Cloudflare's limit for a `--var` (code 10054), so the
    deploy no longer passes `TIER_POLICY`. `access_config.load_policy` reads
    this module when no file is reachable.
    """
    text = json.dumps(json.loads((WORKER_ROOT / "tiers.json").read_text(encoding="utf-8")),
                      separators=(",", ":"), ensure_ascii=False)
    (out / "tier_policy.py").write_text(
        "# Generated from api/worker/tiers.json by vendor.py. Do not edit.\n"
        + "TEXT = " + repr(text) + "\n",
        encoding="utf-8",
    )


def write_sandbox_data(out: Path) -> None:
    """Embed the decision sandbox's synthetic snapshot and vocabulary (MODEL-675).

    The snapshot compiler never runs in the isolate, so `sandbox_build` runs
    here, on the public checkout alone, and writes the `sandbox_data` module
    that answers `test_` keys on decide and vocabulary. Every bundle gets it,
    with or without `--data-dir`: it holds no catalogue data.
    """
    if str(REPO_ROOT) not in sys.path:
        sys.path.insert(0, str(REPO_ROOT))
    from api.worker import sandbox_build

    sandbox_build.write(out)


def snapshot_metadata(raw: bytes) -> dict:
    """Keep detached authentication fields without a resident successor index."""
    envelope = json.loads(gzip.decompress(raw))
    return {
        "content_hash": envelope["content_hash"],
        "signature": envelope["signature"],
        "snapshot_id": envelope["snapshot_id"],
        "valid_from": envelope["content"].get("valid_from"),
        "valid_until": envelope["content"].get("valid_until"),
        "blob_sha256": hashlib.sha256(raw).hexdigest(),
    }


_CATALOGUE_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_EXPORT_PATHS = (
    "rank/candidates.json",
    "rank/hardware.json",
    "policy/catalogue.json",
    "decision/snapshot.json.gz",
    "decision/vocabulary.json",
)
_SUCCESSOR_SNAPSHOT_REL = "decision/snapshot-successor.json.gz"
_SUCCESSOR_VOCABULARY_REL = "decision/vocabulary-successor.json"


def resolve_catalogue_version(explicit: str | None = None, *, data_dir: Path | None = None) -> str:
    """Resolve and validate the version segment used under ``catalogue/<version>/``."""
    candidate = (explicit or "").strip()
    if not candidate:
        for var in ("CATALOGUE_VERSION", "BUILD_COMMIT", "GITHUB_SHA"):
            value = (os.environ.get(var) or "").strip()
            if value:
                candidate = value
                break
    if not candidate:
        for root in (data_dir, REPO_ROOT):
            if root is None:
                continue
            probe = subprocess.run(
                ["git", "-C", str(root), "rev-parse", "--short=12", "HEAD"],
                capture_output=True, text=True, check=False,
            )
            if probe.returncode == 0 and probe.stdout.strip():
                candidate = probe.stdout.strip()
                break
    candidate = candidate or "dev"
    if candidate in (".", "..") or not _CATALOGUE_VERSION_RE.fullmatch(candidate):
        raise ValueError(f"invalid catalogue version: {candidate!r}")
    return candidate


def write_catalogue_export(api: Path, catalogue_out: Path, version: str) -> dict:
    """Emit deterministic ``.gz`` exports and ``manifest.json`` under ``<out>/catalogue/<version>/``."""
    validated = resolve_catalogue_version(version)
    paths = list(_EXPORT_PATHS)
    if (api / _SUCCESSOR_SNAPSHOT_REL).is_file():
        paths.extend((_SUCCESSOR_SNAPSHOT_REL, _SUCCESSOR_VOCABULARY_REL))
    version_dir = catalogue_out / "catalogue" / validated
    if version_dir.exists():
        shutil.rmtree(version_dir)
    version_dir.mkdir(parents=True, exist_ok=True)
    files: list[dict] = []
    snapshots: dict[str, dict] = {}
    for rel in paths:
        raw = (api / rel).read_bytes()
        compressed = gzip.compress(raw, mtime=0)
        rel_gz = f"{rel}.gz"
        key = f"catalogue/{validated}/{rel_gz}"
        target = version_dir / rel_gz
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_bytes(compressed)
        files.append({
            "path": "/api/" + rel,
            "rel_path": rel_gz,
            "key": key,
            "sha256": hashlib.sha256(compressed).hexdigest(),
            "uncompressed_sha256": hashlib.sha256(raw).hexdigest(),
            "compressed_bytes": len(compressed),
            "uncompressed_bytes": len(raw),
        })
        if rel == _SUCCESSOR_SNAPSHOT_REL:
            snapshots["/api/" + rel] = snapshot_metadata(raw)
    manifest = {
        "schema_version": 1,
        "version": validated,
        "key_prefix": f"catalogue/{validated}",
        "files": files,
        "snapshots": snapshots,
    }
    (version_dir / "manifest.json").write_text(
        json.dumps(manifest, indent=2, sort_keys=True) + "\n",
        encoding="utf-8",
    )
    return manifest


def bundle_data(
    out: Path,
    data_dir: Path,
    *,
    private: bool = False,
    catalogue_out: Path | None = None,
    catalogue_version: str | None = None,
    skip_bundled_data: bool = False,
) -> None:
    """Generate private data as an imported module and/or versioned R2 catalogue directory."""
    with tempfile.TemporaryDirectory(prefix="modelspec-worker-") as tmp:
        site = Path(tmp) / "site"
        env = dict(os.environ, DATA_SPLIT_ENABLED="false", MODELSPEC_REQUIRE_DATA_DIR="1",
                   MODELSPEC_DATA_DIR=str(data_dir.resolve()))
        # Build output and exceptions may contain private rows. Emit only status.
        completed = subprocess.run(
            [sys.executable, str(Path(__file__).resolve()), "--export-data", str(site),
             "--data-dir", str(data_dir.resolve()), *(["--private-data"] if private else [])],
            cwd=REPO_ROOT, env=env, capture_output=True,
        )
        stderr = completed.stderr.decode("utf-8", errors="replace").splitlines()
        for line in stderr:
            if line.startswith("premier models:"):
                print(_public_log_line(line, data_dir=data_dir), file=sys.stderr)
        if completed.returncode:
            # The child emits only path/category diagnostics in private mode.
            for line in stderr:
                if line.startswith(("Worker bundle build failed: path=", "uncited policy rows:")):
                    print(_public_log_line(line, data_dir=data_dir), file=sys.stderr)
            raise RuntimeError("private Worker data build failed")
        api = site
        if catalogue_out is not None:
            version = resolve_catalogue_version(catalogue_version, data_dir=data_dir)
            write_catalogue_export(api, catalogue_out, version)
        if skip_bundled_data:
            return
        paths = _EXPORT_PATHS
        successor = _SUCCESSOR_SNAPSHOT_REL
        if (api / successor).is_file():
            paths += (successor, _SUCCESSOR_VOCABULARY_REL)
        blobs = {}
        snapshots = {}
        for rel in paths:
            raw = (api / rel).read_bytes()
            blobs["/api/" + rel] = base64.b64encode(gzip.compress(raw, mtime=0)).decode("ascii")
            if rel == successor:
                snapshots["/api/" + rel] = snapshot_metadata(raw)
        (out / "bundled_data.py").write_text(bundled_data_source(blobs, snapshots),
                                             encoding="utf-8")


def bundled_data_source(blobs: dict[str, str], snapshots: dict[str, dict]) -> str:
    """The generated `bundled_data` module for compressed, base64 export blobs."""
    return (
        "# Generated private Worker data. Never publish as a site asset.\n"
        "import base64, gzip, io\n"
        + "BLOBS = " + repr(blobs) + "\n"
        + "SNAPSHOTS = " + repr(snapshots) + "\n"
        + "def read(path):\n    value = BLOBS.get(path)\n"
          "    return gzip.decompress(base64.b64decode(value)) if value else None\n"
        # MODEL-417: decompress while decoding, never holding a whole export.
        + "def stream(path):\n    value = BLOBS.get(path)\n"
          "    return gzip.GzipFile(fileobj=io.BytesIO(base64.b64decode(value))) if value else None\n"
    )


_coverage_log_ready = False
_DETAIL_NAME = "modelspec-private-build-detail.txt"
_COVERAGE_LINE = re.compile(
    r"^(premier models: known \d+, explicit null \d+, gap \d+; "
    r"gap labs outside premier:)(.*)$"
)
_UNCITED_LINE = re.compile(r"^uncited policy rows: \d+$")
_FAILED_LINE = re.compile(
    r"^Worker bundle build failed: path=(.*); category=([A-Za-z_][A-Za-z0-9_]*)$"
)


def _private_detail_file() -> Path:
    """A runner temp file. No deploy step uploads it."""
    raw = os.environ.get("RUNNER_TEMP")
    directory = Path(raw) if raw else Path(tempfile.gettempdir())
    directory.mkdir(parents=True, exist_ok=True)
    return directory / _DETAIL_NAME


def _stash_private_detail(text: str) -> str:
    """Keep identifiers off the log. Return the file's name, not its path."""
    path = _private_detail_file()
    with path.open("a", encoding="utf-8") as handle:
        handle.write(text.rstrip("\n") + "\n")
    return path.name


def _public_log_line(line: str, *, data_dir: Path | None = None) -> str:
    """Counts and fixed words. Identifiers from the private directory stay in the detail file."""
    text = line.strip()
    coverage = _COVERAGE_LINE.match(text)
    if coverage:
        head, tail = coverage.group(1), coverage.group(2).strip()
        if not tail or tail == _DETAIL_NAME:
            return f"{head} {tail}".rstrip() if tail else head
        _stash_private_detail(tail)
        return f"{head} {_DETAIL_NAME}"
    if _UNCITED_LINE.fullmatch(text):
        return text
    failed = _FAILED_LINE.fullmatch(text)
    if failed is not None and data_dir is not None:
        path, category = failed.group(1), failed.group(2)
        allowed = {str(data_dir), str(data_dir.resolve())}
        if path in allowed:
            return text
        _stash_private_detail(path)
        shown = f"Worker bundle build failed: path={data_dir}; category={category}"
        return f"{shown}\n{_DETAIL_NAME}"
    if text == _DETAIL_NAME:
        return text
    _stash_private_detail(text)
    return _DETAIL_NAME


class _PrivateDetailHandler(logging.Handler):
    """The private export's snapshot log: counts on stderr, identifiers in the detail file."""

    def emit(self, record: logging.LogRecord) -> None:
        try:
            print(_public_log_line(record.getMessage()), file=sys.stderr)
        except Exception:
            self.handleError(record)


def _show_coverage_log() -> None:
    """Attach the snapshot logger to this child's stderr so the parent can forward it."""
    global _coverage_log_ready
    if _coverage_log_ready:
        return
    log = logging.getLogger("decision.snapshot")
    log.setLevel(logging.INFO)
    # Last-resort handling would write the raw warning, identifiers included.
    log.propagate = False
    log.addHandler(_PrivateDetailHandler())
    _coverage_log_ready = True


def require_consistent_modalities(cards: list, facts: list | None = None) -> None:
    """MODEL-457: private data must not publish a card whose modality flags contradict its lists.

    MODEL-462: a list that contradicts the card's filed modality facts (``facts``, each
    card's front-matter ``facts`` in the order of ``cards``) is a warning only: a count
    on stderr, never a stop, until the data step that fixes the existing ones.
    """
    contradictions = [
        f"{card.identity.model_id}: {error}"
        for card in cards for error in card.modality_errors()
    ]
    if contradictions and os.environ.get("MODELSPEC_ALLOW_MODALITY_CONTRADICTIONS") != "1":
        raise SystemExit("modality flag contradicts list:\n" + "\n".join(contradictions))
    if facts is not None:
        warned = sum(len(card.modality_fact_errors(card_facts))
                     for card, card_facts in zip(cards, facts, strict=True))
        if warned:
            print(f"warning: {warned} modality list contradiction(s) with filed modality facts",
                  file=sys.stderr)


def export_data(out: Path, data_dir: Path, *, private: bool = False) -> None:
    """Build only the exports consumed by the Worker, using the shared builders. ``private``
    (``--private-data``) applies MODEL-491's counting rule; it is the caller's statement, never
    read from the data directory."""
    sys.path.insert(0, str(REPO_ROOT))
    _show_coverage_log()
    from datetime import UTC, date, datetime
    from api import policy_catalogue as policy_export
    from api.ranking import export as ranking
    from decision import build_info as export
    from decision import hardware_devices as hardware
    from decision import registry, snapshot
    from decision import repo_load
    from decision import vocabulary_writer
    from schema import data_source
    from schema.card import ModelCard
    from schema.graph import derive_graph

    with tempfile.TemporaryDirectory(prefix="modelspec-worker-root-") as tmp:
        root = data_source.overlay(REPO_ROOT, data_dir, Path(tmp) / "root")
        registry.use_root(root)
        models = repo_load.load_models(root, private=private)
        cards = [ModelCard.from_yaml_file(str(model.path)) for model in models]
        require_consistent_modalities(cards, [model.front.get("facts") for model in models])
        build = export.make_build(repo_load.load_catalogue(root), root).to_json()
        devices = hardware.load_devices(root)
        graph = derive_graph(cards, hardware.device_classes(devices))
        hardware.compute(graph, cards, devices)
        ranking.write_export(
            out / "rank", cards, graph, build,
            cited_facts={model.model_id: model.cited_facts for model in models if model.cited_facts},
        )
        policy_export.write_export(out, cards, build)
        require_cited_policy(out / "policy/catalogue.json")
        successor = out / "decision/snapshot-successor.json.gz"
        successor_vocabulary = out / "decision/vocabulary-successor.json"
        successor.unlink(missing_ok=True)
        successor_vocabulary.unlink(missing_ok=True)
        current = snapshot.build_from_repo(
            root, premier=root / "premier/slice-1.yaml", as_of=datetime.now(UTC).date(),
            private=private,
        )
        written = current.write(out / "decision/snapshot.json.gz")
        vocabulary_path = out / "decision/vocabulary.json"
        vocabularies = [(written, vocabulary_path)]
        valid_until = current.content.get("valid_until")
        if valid_until is not None:
            snapshot.build_from_repo(
                root, premier=root / "premier/slice-1.yaml", as_of=date.fromisoformat(valid_until),
                private=private,
            ).write(successor)
            vocabularies.insert(0, (successor, successor_vocabulary))
        from api.worker.src.display_vocabulary import facet_values, trim
        display_models = {model.model_id for model in models
                          if model.front.get("lifecycle") != "retired"}
        values = facet_values(registry.default())
        for snapshot_path, target in vocabularies:
            vocabulary_writer.write_decision_vocabulary(root, snapshot_path, key=snapshot.env_key())
            vocabulary = trim(json.loads(vocabulary_path.read_text()), model_ids=display_models, facet_values=values)
            target.write_text(json.dumps(vocabulary), encoding="utf-8")


def require_cited_policy(path: Path) -> None:
    """Refuse uncited residency claims in the private bundled catalogue."""
    policy = json.loads(path.read_text())
    uncited = sum(row["primary_provider"]["data_residency_disclosure"] == "published"
                  and not (row["primary_provider"]["data_residency_source"] or {}).get("read_on")
                  for row in policy["models"])
    if uncited:
        print(f"uncited policy rows: {uncited}", file=sys.stderr)
        error = ValueError("uncited policy catalogue")
        error.filename = str(path)
        raise error


def check_imports_are_stdlib_only(bundle: Path) -> list[str]:
    """Import the bundle in isolation and report undeclared dependencies.

    Returns the offending top-level module names, empty when the bundle is
    clean. Run in a subprocess by the caller so the repository's own already
    imported `pipeline.ranking` cannot mask a missing dependency.
    """
    before = set(sys.modules)
    sys.path.insert(0, str(bundle))
    try:
        import api.ranking.report  # noqa: F401 - imported for its side effects
        import decision.registry
        import decision.snapshot_loader  # noqa: F401 - imported for its side effects

        registry = decision.registry.default()
        if not registry.allowed_values(registry.facet("model.fits_hardware")):
            return ["hardware/ (no device IDs reached the bundle)"]
    finally:
        sys.path.remove(str(bundle))
    # Importing left `__pycache__` beside the sources. Remove it so generated
    # bytecode is never mistaken for a source module by a later bundle step.
    for cached in bundle.rglob("__pycache__"):
        shutil.rmtree(cached, ignore_errors=True)
    pulled = {name.split(".", 1)[0] for name in set(sys.modules) - before}
    return sorted(
        name for name in pulled
        if name not in ALLOWED_TOP_LEVEL
        and name not in sys.stdlib_module_names
        and not name.startswith("_")
    )


def main() -> int:
    """Run the vendoring CLI; the data-dir environment it sets does not outlive the call."""
    previous = os.environ.get("MODELSPEC_DATA_DIR")
    try:
        return _main()
    finally:
        if previous is None:
            os.environ.pop("MODELSPEC_DATA_DIR", None)
        else:
            os.environ["MODELSPEC_DATA_DIR"] = previous


def _main() -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", default=None, help="Bundle root (default: src/).")
    parser.add_argument("--data-dir", type=Path, default=None)
    parser.add_argument("--export-data", type=Path, default=None, help=argparse.SUPPRESS)
    parser.add_argument("--private-data", action="store_true",
                        help="--data-dir is the private data: apply MODEL-491's counting rule.")
    parser.add_argument("--catalogue-out", type=Path, default=None,
                        help="Emit versioned .gz catalogue files + manifest.json for R2 upload.")
    parser.add_argument("--catalogue-version", default=None,
                        help="Version segment under catalogue/<version>/ (default: CATALOGUE_VERSION/BUILD_COMMIT/GITHUB_SHA/HEAD).")
    parser.add_argument("--skip-bundled-data", action="store_true",
                        help="Omit bundled_data.py from the Worker bundle (for R2-backed deploys).")
    parser.add_argument("--check", action="store_true",
                        help="Also import the bundle and fail on a non-stdlib dependency.")
    args = parser.parse_args()

    if args.private_data and args.data_dir is None:
        print("--private-data requires --data-dir", file=sys.stderr)
        return 2
    if args.catalogue_out is not None and args.data_dir is None:
        print("--catalogue-out requires --data-dir", file=sys.stderr)
        return 2
    if os.environ.get("MODELSPEC_REQUIRE_DATA_DIR") == "1" and args.data_dir is None:
        print("private Worker build requires --data-dir", file=sys.stderr)
        return 2
    if args.data_dir is not None and not os.environ.get("MODELSPEC_SNAPSHOT_KEY"):
        print("private Worker build requires the snapshot verification key", file=sys.stderr)
        return 2
    if args.data_dir is not None:
        # MODEL-510: the terms register's forbids class applies to every private export.
        sys.path.insert(0, str(REPO_ROOT))
        from decision import retention
        retention.use_data_dir(args.data_dir.resolve())
    try:
        if args.export_data is not None:
            export_data(args.export_data, args.data_dir, private=args.private_data)
            return 0
        bundle = build(
            Path(args.out) if args.out else None,
            data_dir=args.data_dir,
            private=args.private_data,
            catalogue_out=args.catalogue_out,
            catalogue_version=args.catalogue_version,
            skip_bundled_data=args.skip_bundled_data,
        )
        print(f"vendored {len(SOURCES)} files into {bundle}")
        if args.check:
            stray = check_imports_are_stdlib_only(bundle)
            if stray:
                print(
                    "error: the Worker bundle imports modules the isolate does not have: "
                    + ", ".join(stray),
                    file=sys.stderr,
                )
                return 1
            print("bundle imports cleanly with only declared dependencies")
    except SystemExit as error:
        if args.data_dir is None:
            raise
        code = error.code
        if isinstance(code, int):
            status = code
        elif code is None:
            status = 0
        else:
            status = 1
        if status != 0:
            if isinstance(code, str) and code:
                print(_stash_private_detail(code), file=sys.stderr)
            print(
                f"Worker bundle build failed: path={args.data_dir}; category=SystemExit",
                file=sys.stderr,
            )
        return status
    except Exception as error:
        if args.data_dir is None:
            traceback.print_exc()
        else:
            # Exception messages and validation errors can contain private values.
            path = getattr(error, "filename", None)
            if path is None and getattr(error, "_modelspec_redacted", False):
                path = str(error).split(": line ", 1)[0]
            shown = str(args.data_dir)
            if path and path not in {shown, str(args.data_dir.resolve())}:
                print(_stash_private_detail(str(path)), file=sys.stderr)
            print(
                f"Worker bundle build failed: path={shown}; category={type(error).__name__}",
                file=sys.stderr,
            )
        return 2
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
