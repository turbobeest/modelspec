"""Tests for R2 CATALOGUE lazy loader, versioned export emitter, and upload CLI (MODEL-680)."""

from __future__ import annotations

import asyncio
import gzip
import hashlib
import importlib.util
import io
import json
import shutil
import subprocess
import sys
import time
from pathlib import Path
from types import SimpleNamespace

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_SRC = REPO_ROOT / "api" / "worker" / "src"

if str(WORKER_SRC) not in sys.path:
    sys.path.insert(0, str(WORKER_SRC))

import catalogue_store  # noqa: E402
import entry_exports  # noqa: E402
from scripts import upload_catalogue  # noqa: E402
from tests.test_x402 import _entry_env, _Req, entry  # noqa: E402, F401


def _load_vendor():
    spec = importlib.util.spec_from_file_location(
        "modelspec_vendor_catalogue_test", REPO_ROOT / "api" / "worker" / "vendor.py",
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


class _JsNull:
    """Stand-in matching Pyodide's JsNull proxy type name."""


_JsNull.__name__ = "JsNull"


class _FakeArrayBuffer:
    def __init__(self, payload: bytes):
        self._payload = payload

    def to_py(self) -> bytes:
        return self._payload


class _FakeR2Object:
    def __init__(
        self,
        payload: bytes,
        *,
        http_etag: str | None = None,
        mode: str = "arrayBuffer",
    ):
        self._payload = payload
        self.httpEtag = http_etag
        self._mode = mode
        self.body_reads = 0

    async def arrayBuffer(self):
        if self._mode != "arrayBuffer":
            raise AttributeError("not arrayBuffer mode")
        self.body_reads += 1
        return _FakeArrayBuffer(self._payload)

    async def bytes(self):
        self.body_reads += 1
        return self._payload


class _FakeR2BytesOnly:
    def __init__(self, payload: bytes, *, etag: str | None = None):
        self._payload = payload
        self.etag = etag

    async def bytes(self) -> bytes:
        return self._payload


class _FakeR2BodyStream:
    def __init__(self, payload: bytes):
        self.body = io.BytesIO(payload)


class _FakeBucket:
    def __init__(self, objects: dict[str, object] | None = None, *, missing_sentinel=None):
        self.objects = dict(objects or {})
        self.missing_sentinel = missing_sentinel
        self.calls: list[str] = []

    async def get(self, key: str):
        self.calls.append(key)
        if key not in self.objects:
            return self.missing_sentinel
        return self.objects[key]


@pytest.fixture(autouse=True)
def _reset_catalogue_cache():
    catalogue_store.clear_cache()
    yield
    catalogue_store.clear_cache()


# ---------------------------------------------------------------------------
# 1. Key derivation & path-traversal refusal
# ---------------------------------------------------------------------------


def test_object_key_maps_api_paths_deterministically():
    assert catalogue_store.object_key("/api/decision/snapshot.json", "abc1234") == (
        "catalogue/abc1234/decision/snapshot.json.gz"
    )
    assert catalogue_store.object_key("/api/decision/snapshot.json.gz", "abc1234") == (
        "catalogue/abc1234/decision/snapshot.json.gz.gz"
    )
    assert catalogue_store.object_key("/api/policy/catalogue.json", "v1.2-rc_3") == (
        "catalogue/v1.2-rc_3/policy/catalogue.json.gz"
    )
    assert catalogue_store.manifest_key("abc1234") == "catalogue/abc1234/manifest.json"


@pytest.mark.parametrize(
    "bad_path",
    [
        "",
        "/",
        "/api/",
        "/api",
        "api/policy/catalogue.json",
        "/other/policy/catalogue.json",
        "/api/../secret.json",
        "/api/policy/../../etc/passwd",
        "/api/./policy/catalogue.json",
        "/api/policy//catalogue.json",
        "/api/policy/catalogue.json/",
        "/api/policy\\catalogue.json",
        "/api/policy/catalogue.json?foo=bar",
        "/api/policy/catalogue.json#frag",
        "/api/policy/catalogue.json\x00.txt",
        " /api/policy/catalogue.json",
        "https://modelspec.dev/api/policy/catalogue.json",
    ],
)
def test_object_key_refuses_traversal_and_invalid_paths(bad_path: str):
    with pytest.raises(ValueError):
        catalogue_store.object_key(bad_path, "abc1234")


@pytest.mark.parametrize("bad_version", ["", ".", "..", "../evil", "a/b", "a\\b", "v 1", "v1\n"])
def test_object_key_and_manifest_key_refuse_invalid_versions(bad_version: str):
    with pytest.raises(ValueError):
        catalogue_store.object_key("/api/policy/catalogue.json", bad_version)
    with pytest.raises(ValueError):
        catalogue_store.manifest_key(bad_version)


def test_bucket_and_version_resolution_handles_precedence_and_jsnull():
    bucket = _FakeBucket()
    assert catalogue_store.catalogue_bucket(None) is None
    assert catalogue_store.catalogue_bucket(SimpleNamespace()) is None
    assert catalogue_store.catalogue_bucket(SimpleNamespace(CATALOGUE=_JsNull())) is None
    assert catalogue_store.catalogue_bucket(SimpleNamespace(CATALOGUE=bucket)) is bucket

    env_both = SimpleNamespace(
        CATALOGUE=bucket, CATALOGUE_VERSION="cat-v2", BUILD_COMMIT="commit-1",
    )
    assert catalogue_store.catalogue_version(env_both) == "cat-v2"
    assert catalogue_store.is_configured(env_both) is True

    env_commit = SimpleNamespace(CATALOGUE=bucket, BUILD_COMMIT="commit-1")
    assert catalogue_store.catalogue_version(env_commit) == "commit-1"
    assert catalogue_store.is_configured(env_commit) is True

    env_no_ver = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION=_JsNull(), BUILD_COMMIT="  ")
    assert catalogue_store.catalogue_version(env_no_ver) is None
    assert catalogue_store.is_configured(env_no_ver) is False


# ---------------------------------------------------------------------------
# 2. Async R2 reads, streaming, bounded LRU cache, fail-closed, conditional ETag
# ---------------------------------------------------------------------------


def test_read_catalogue_supports_bytes_stream_arraybuffer_bytes_method_and_body():
    payload = json.dumps({"ok": True, "models": ["a", "b"]}).encode("utf-8")
    gz = gzip.compress(payload, mtime=0)
    key_a = "catalogue/v1/rank/candidates.json.gz"
    key_b = "catalogue/v1/rank/hardware.json.gz"
    key_c = "catalogue/v1/policy/catalogue.json.gz"
    key_d = "catalogue/v1/decision/vocabulary.json.gz"

    bucket = _FakeBucket({
        key_a: _FakeR2Object(gz, http_etag='"etag-a"'),
        key_b: _FakeR2BytesOnly(gz, etag="etag-b"),
        key_c: _FakeR2BodyStream(gz),
        key_d: gz,
    })
    env = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION="v1")

    configured, data_a = asyncio.run(
        catalogue_store.read_catalogue(env, "/api/rank/candidates.json", cache=False)
    )
    assert configured is True and data_a == payload

    configured, stream_a = asyncio.run(
        catalogue_store.read_catalogue(
            env, "https://modelspec.dev/api/rank/candidates.json", stream=True, cache=False,
        )
    )
    assert configured is True and isinstance(stream_a, gzip.GzipFile)
    with stream_a:
        assert stream_a.read() == payload

    for path in (
        "/api/rank/hardware.json",
        "/api/policy/catalogue.json",
        "/api/decision/vocabulary.json",
    ):
        ok, raw = asyncio.run(catalogue_store.read_catalogue(env, path, cache=False))
        assert ok is True and raw == payload


def test_read_catalogue_fail_closed_on_missing_object_and_passthrough_when_unbound():
    bucket = _FakeBucket({}, missing_sentinel=_JsNull())
    env = SimpleNamespace(CATALOGUE=bucket, BUILD_COMMIT="v1")

    configured, missing = asyncio.run(
        catalogue_store.read_catalogue(env, "/api/policy/catalogue.json")
    )
    assert configured is True
    assert missing is None
    assert bucket.calls == ["catalogue/v1/policy/catalogue.json.gz"]

    unbound_env = SimpleNamespace(BUILD_COMMIT="v1")
    configured, result = asyncio.run(
        catalogue_store.read_catalogue(unbound_env, "/api/policy/catalogue.json")
    )
    assert configured is False
    assert result is None


def test_bounded_single_slice_lru_cache_evicts_previous_export_and_skips_oversized():
    gz_a = gzip.compress(b'{"slice":"a"}', mtime=0)
    gz_b = gzip.compress(b'{"slice":"b"}', mtime=0)
    bucket = _FakeBucket({
        "catalogue/v1/rank/candidates.json.gz": _FakeR2Object(gz_a, http_etag='"ea"'),
        "catalogue/v1/policy/catalogue.json.gz": _FakeR2Object(gz_b, http_etag='"eb"'),
    })
    env = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION="v1")
    cache = catalogue_store.CatalogueCache(max_entries=1, max_bytes=1024)

    ok1, data1 = asyncio.run(
        catalogue_store.read_catalogue(env, "/api/rank/candidates.json", cache=cache)
    )
    ok2, data2 = asyncio.run(
        catalogue_store.read_catalogue(env, "/api/rank/candidates.json", cache=cache)
    )
    assert ok1 and ok2 and data1 == data2 == b'{"slice":"a"}'
    assert len(bucket.calls) == 1
    assert cache.hits == 1 and cache.misses == 1 and len(cache) == 1

    # Reading a second slice evicts the first (single-active-slice discipline).
    ok3, data3 = asyncio.run(
        catalogue_store.read_catalogue(env, "/api/policy/catalogue.json", cache=cache)
    )
    assert ok3 and data3 == b'{"slice":"b"}'
    assert len(cache) == 1 and cache.evictions == 1

    # Tiny byte ceiling refuses to cache oversized blobs.
    tiny_cache = catalogue_store.CatalogueCache(max_entries=4, max_bytes=4)
    asyncio.run(catalogue_store.read_catalogue(env, "/api/rank/candidates.json", cache=tiny_cache))
    assert len(tiny_cache) == 0


def test_snapshot_fetcher_conditional_etag_304_200_404_and_early_etag_short_circuit():
    snap_bytes = gzip.compress(b'{"snapshot_id":"snap_1"}', mtime=0)
    r2_gz = gzip.compress(snap_bytes, mtime=0)
    r2_obj = _FakeR2Object(r2_gz, http_etag='"r2-etag-1"')
    bucket = _FakeBucket({
        "catalogue/v1/decision/snapshot.json.gz.gz": r2_obj,
    })
    env = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION="v1")
    entry_stub = SimpleNamespace(_Fetched=entry_exports._Fetched)

    fetcher = entry_exports.snapshot_fetcher(
        entry_stub, "https://modelspec.dev/api/decision/snapshot.json.gz", env=env,
    )
    # Matching httpEtag before cache warm short-circuits without reading arrayBuffer!
    cached_skip = asyncio.run(
        catalogue_store.fetch_catalogue(
            env, "/api/decision/snapshot.json.gz", if_none_match='"r2-etag-1"', cache=False,
        )
    )
    assert cached_skip == (True, 304, '"r2-etag-1"', None)
    assert r2_obj.body_reads == 0

    first = asyncio.run(fetcher(None))
    assert first.status == 200
    assert first.etag == '"r2-etag-1"'
    assert first.body == snap_bytes
    assert r2_obj.body_reads == 1

    second = asyncio.run(fetcher('"r2-etag-1"'))
    assert second.status == 304
    assert second.etag == '"r2-etag-1"'
    assert second.body is None

    # Missing object fails closed as 404 (never falls through to HTTP).
    missing_fetcher = entry_exports.snapshot_fetcher(
        entry_stub, "https://modelspec.dev/api/decision/snapshots/snap_missing.json.gz", env=env,
    )
    missing = asyncio.run(missing_fetcher(None))
    assert missing.status == 404
    assert missing.body is None

    # Object without httpEtag uses sha256 of decompressed bytes for conditional 304.
    plain_bucket = _FakeBucket({
        "catalogue/v2/decision/snapshot.json.gz.gz": r2_gz,
    })
    plain_env = SimpleNamespace(CATALOGUE=plain_bucket, CATALOGUE_VERSION="v2")
    plain_fetcher = entry_exports.snapshot_fetcher(
        entry_stub, "https://modelspec.dev/api/decision/snapshot.json.gz", env=plain_env,
    )
    expected_sha = hashlib.sha256(snap_bytes).hexdigest()
    got_200 = asyncio.run(plain_fetcher(None))
    assert got_200.status == 200 and got_200.etag == expected_sha
    got_304 = asyncio.run(plain_fetcher(expected_sha))
    assert got_304.status == 304 and got_304.body is None


def test_read_manifest_decodes_and_handles_missing_and_unbound():
    manifest = {"schema_version": 1, "version": "v1", "files": []}
    bucket = _FakeBucket({
        "catalogue/v1/manifest.json": json.dumps(manifest).encode("utf-8"),
    })
    env = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION="v1")
    ok, parsed = asyncio.run(catalogue_store.read_manifest(env))
    assert ok is True and parsed == manifest

    ok_missing, parsed_missing = asyncio.run(
        catalogue_store.read_manifest(SimpleNamespace(CATALOGUE=_FakeBucket(), CATALOGUE_VERSION="v1"))
    )
    assert ok_missing is True and parsed_missing is None

    ok_unbound, parsed_unbound = asyncio.run(catalogue_store.read_manifest(SimpleNamespace()))
    assert ok_unbound is False and parsed_unbound is None


# ---------------------------------------------------------------------------
# 3. Seamless entry_exports integration & fallback when env.CATALOGUE absent
# ---------------------------------------------------------------------------


def _make_entry_stub(*, bundled=None, http_map=None):
    http_calls: list[str] = []

    class _FakeResp:
        def __init__(self, status: int, body: str):
            self.status = status
            self.ok = 200 <= status < 300
            self._body = body

        async def text(self) -> str:
            return self._body

    async def fake_fetch(url: str, options=None):
        http_calls.append(url)
        if http_map and url in http_map:
            return _FakeResp(200, http_map[url])
        return _FakeResp(404, "")

    def fake_bundled_read(url: str, *, stream: bool = False):
        if bundled is None:
            return False, None
        from urllib.parse import urlparse
        raw = bundled.get(urlparse(url).path)
        if raw is None:
            return True, None
        return True, io.BytesIO(raw) if stream else raw

    stub = SimpleNamespace(
        CANDIDATES_PATH="/api/rank/candidates.json",
        HARDWARE_PATH="/api/rank/hardware.json",
        POLICY_PATH="/api/policy/catalogue.json",
        DECISION_SNAPSHOT_PATH="/api/decision/snapshot.json.gz",
        EXPORT_TTL_SECONDS=300,
        time=time,
        _Fetched=entry_exports._Fetched,
        _bundled_read=fake_bundled_read,
        _has_bundled_data=lambda: bundled is not None,
        fetch=fake_fetch,
        _cache={"at": 0.0, "candidates": None, "hardware": None, "prepared": None, "error": None},
        _policy_cache={"at": 0.0, "catalogue": None, "error": None},
        _http_calls=http_calls,
    )
    stub._read_rank_export = lambda origin: entry_exports.read_rank_export(stub, origin)
    stub._get_json = lambda url: entry_exports.get_json(stub, url)
    stub._read_policy_catalogue = lambda origin: entry_exports.read_policy_catalogue(stub, origin)
    return stub


def test_entry_exports_reads_from_catalogue_and_falls_back_when_unbound():
    rank_payload = {
        "build": {"commit": "r2-test"},
        "candidates": [
            {"model_id": "acme/m1", "display_name": "M1", "provider": "acme",
             "benchmark_scores": {"humaneval": 80.0}},
        ],
    }
    hw_payload = {"hardware": [{"id": "gpu-1", "name": "GPU 1"}]}
    policy_payload = {
        "build": {"commit": "r2-test"},
        "models": [{
            "model_id": "acme/m1",
            "display_name": "M1",
            "provider": "acme",
            "primary_provider": {"slug": "acme", "data_residency_disclosure": "none"},
        }],
    }
    vocab_payload = {"snapshot": "snap_r2", "facets": []}

    bucket = _FakeBucket({
        "catalogue/v9/rank/candidates.json.gz": gzip.compress(
            json.dumps(rank_payload).encode(), mtime=0),
        "catalogue/v9/rank/hardware.json.gz": gzip.compress(
            json.dumps(hw_payload).encode(), mtime=0),
        "catalogue/v9/policy/catalogue.json.gz": gzip.compress(
            json.dumps(policy_payload).encode(), mtime=0),
        "catalogue/v9/decision/vocabulary.json.gz": gzip.compress(
            json.dumps(vocab_payload).encode(), mtime=0),
    })
    env = SimpleNamespace(CATALOGUE=bucket, CATALOGUE_VERSION="v9")

    # 1. Bound CATALOGUE reads everything from R2 with zero HTTP calls.
    stub = _make_entry_stub()
    candidates, hardware = asyncio.run(
        entry_exports.load_export(stub, "https://modelspec.dev", env=env)
    )
    assert candidates["build"]["commit"] == "r2-test"
    assert hardware == hw_payload
    assert len(stub._cache["prepared"]) == 1

    policy = asyncio.run(
        entry_exports.load_policy_catalogue(stub, "https://modelspec.dev", env=env)
    )
    assert len(policy["models"]) == 1

    vocab, vocab_text = asyncio.run(
        entry_exports.read_vocabulary(stub, "https://modelspec.dev", env=env)
    )
    assert vocab == vocab_payload and json.loads(vocab_text) == vocab_payload
    assert stub._http_calls == []

    # 2. Missing object in bound CATALOGUE fails closed (never falls back to HTTP).
    empty_env = SimpleNamespace(CATALOGUE=_FakeBucket(), CATALOGUE_VERSION="v9")
    with pytest.raises(RuntimeError, match="private catalogue is missing"):
        asyncio.run(entry_exports.get_json(stub, "https://modelspec.dev/api/rank/hardware.json", env=empty_env))
    assert stub._http_calls == []

    # 3. Unbound env falls straight through to bundled_data or HTTP unchanged.
    bundled_stub = _make_entry_stub(bundled={"/api/rank/hardware.json": json.dumps(hw_payload).encode()})
    assert asyncio.run(
        entry_exports.get_json(bundled_stub, "https://modelspec.dev/api/rank/hardware.json")
    ) == hw_payload

    http_stub = _make_entry_stub(
        http_map={"https://modelspec.dev/api/rank/hardware.json": json.dumps(hw_payload)},
    )
    assert asyncio.run(
        entry_exports.get_json(http_stub, "https://modelspec.dev/api/rank/hardware.json")
    ) == hw_payload
    assert http_stub._http_calls == ["https://modelspec.dev/api/rank/hardware.json"]


# ---------------------------------------------------------------------------
# 4. vendor.py --catalogue-out & --skip-bundled-data
# ---------------------------------------------------------------------------


def _write_synthetic_export_dir(api_dir: Path, *, include_successor: bool = True) -> dict[str, bytes]:
    (api_dir / "rank").mkdir(parents=True, exist_ok=True)
    (api_dir / "policy").mkdir(parents=True, exist_ok=True)
    (api_dir / "decision").mkdir(parents=True, exist_ok=True)

    snap_env = {
        "snapshot_id": "snap_current",
        "content_hash": "a" * 64,
        "signature": "sig-current",
        "content": {"valid_from": "2026-10-01", "valid_until": "2026-10-21"},
    }
    files: dict[str, bytes] = {
        "rank/candidates.json": json.dumps({"build": {"commit": "test"}, "candidates": []}).encode(),
        "rank/hardware.json": json.dumps({"hardware": []}).encode(),
        "policy/catalogue.json": json.dumps({"models": []}).encode(),
        "decision/snapshot.json.gz": gzip.compress(json.dumps(snap_env).encode(), mtime=0),
        "decision/vocabulary.json": json.dumps({"snapshot": "snap_current"}).encode(),
    }
    if include_successor:
        succ_env = {
            "snapshot_id": "snap_next",
            "content_hash": "b" * 64,
            "signature": "sig-next",
            "content": {"valid_from": "2026-10-21", "valid_until": None},
        }
        files["decision/snapshot-successor.json.gz"] = gzip.compress(
            json.dumps(succ_env).encode(), mtime=0,
        )
        files["decision/vocabulary-successor.json"] = json.dumps({"snapshot": "snap_next"}).encode()
    for rel, raw in files.items():
        (api_dir / rel).write_bytes(raw)
    return files


def test_vendor_write_catalogue_export_is_deterministic_and_matches_bundled_snapshots(tmp_path: Path):
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    expected_raw = _write_synthetic_export_dir(api_dir, include_successor=True)

    out1 = tmp_path / "cat1"
    out2 = tmp_path / "cat2"
    manifest1 = vendor.write_catalogue_export(api_dir, out1, "deadbeef")
    manifest2 = vendor.write_catalogue_export(api_dir, out2, "deadbeef")

    assert manifest1 == manifest2
    assert manifest1["version"] == "deadbeef"
    assert len(manifest1["files"]) == len(expected_raw)

    # Every .gz file is byte-identical across runs (mtime=0) and matches manifest sha256.
    for entry in manifest1["files"]:
        rel_gz = entry["rel_path"]
        p1 = out1 / "catalogue" / "deadbeef" / rel_gz
        p2 = out2 / "catalogue" / "deadbeef" / rel_gz
        gz_bytes = p1.read_bytes()
        assert gz_bytes == p2.read_bytes()
        assert len(gz_bytes) == entry["compressed_bytes"]
        assert hashlib.sha256(gz_bytes).hexdigest() == entry["sha256"]
        rel = entry["path"].removeprefix("/api/")
        assert gzip.decompress(gz_bytes) == expected_raw[rel]
        assert entry["uncompressed_bytes"] == len(expected_raw[rel])

    # Successor metadata matches vendor.snapshot_metadata (bundled_data.SNAPSHOTS).
    succ_key = "/api/decision/snapshot-successor.json.gz"
    assert manifest1["snapshots"][succ_key] == vendor.snapshot_metadata(
        expected_raw["decision/snapshot-successor.json.gz"]
    )


def test_vendor_build_skip_bundled_data_omits_bundled_data_py(tmp_path: Path, monkeypatch):
    vendor = _load_vendor()
    data_dir = tmp_path / "data"
    (data_dir / "hardware").mkdir(parents=True)
    (data_dir / "registry").mkdir(parents=True)
    for name in ("harnesses.yaml", "providers.yaml", "sources.yaml"):
        shutil.copyfile(REPO_ROOT / "registry" / name, data_dir / "registry" / name)

    def fake_run(cmd, **kwargs):
        site = Path(cmd[cmd.index("--export-data") + 1])
        _write_synthetic_export_dir(site, include_successor=False)
        return SimpleNamespace(returncode=0, stdout=b"", stderr=b"")

    monkeypatch.setattr(vendor.subprocess, "run", fake_run)

    # With --skip-bundled-data + --catalogue-out: NO bundled_data.py, catalogue dir populated.
    bundle_r2 = tmp_path / "bundle-r2"
    cat_out = tmp_path / "r2-out"
    vendor.build(
        bundle_r2,
        data_dir=data_dir,
        catalogue_out=cat_out,
        catalogue_version="v42",
        skip_bundled_data=True,
    )
    assert not (bundle_r2 / "bundled_data.py").exists()
    assert (cat_out / "catalogue" / "v42" / "manifest.json").is_file()
    assert (cat_out / "catalogue" / "v42" / "policy" / "catalogue.json.gz").is_file()

    # Default invocation (skip_bundled_data=False): bundled_data.py IS emitted.
    bundle_default = tmp_path / "bundle-default"
    vendor.build(bundle_default, data_dir=data_dir)
    assert (bundle_default / "bundled_data.py").is_file()


def test_vendor_cli_rejects_catalogue_out_without_data_dir(tmp_path: Path):
    completed = subprocess.run(
        [sys.executable, str(REPO_ROOT / "api/worker/vendor.py"),
         "--catalogue-out", str(tmp_path / "out")],
        capture_output=True, text=True, check=False,
    )
    assert completed.returncode == 2
    assert "--catalogue-out requires --data-dir" in completed.stderr


# ---------------------------------------------------------------------------
# 5. scripts/upload_catalogue.py verification, dry-run, tamper detection & put
# ---------------------------------------------------------------------------


def test_upload_catalogue_dry_run_verifies_manifest_with_zero_subprocess_calls(
    tmp_path: Path, capsys,
):
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    _write_synthetic_export_dir(api_dir, include_successor=False)
    cat_out = tmp_path / "cat"
    vendor.write_catalogue_export(api_dir, cat_out, "sha-001")

    def fail_runner(*args, **kwargs):
        raise AssertionError("dry-run must never invoke subprocess")

    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
        runner=fail_runner,
    )
    assert code == 0
    out = capsys.readouterr().out
    lines = [line for line in out.splitlines() if line.startswith("DRY-RUN ")]
    assert len(lines) == 6  # 5 exports + manifest.json last
    assert lines[-1].startswith("DRY-RUN modelspec-catalogue/catalogue/sha-001/manifest.json ")
    assert "compressed_bytes=" in lines[0] and "sha256=" in lines[0]


def test_upload_catalogue_detects_tampered_gz_and_traversal_keys(tmp_path: Path, capsys):
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    _write_synthetic_export_dir(api_dir, include_successor=False)
    cat_out = tmp_path / "cat"
    vendor.write_catalogue_export(api_dir, cat_out, "sha-002")

    # Tamper with one .gz file after manifest generation.
    target = cat_out / "catalogue" / "sha-002" / "policy" / "catalogue.json.gz"
    original = target.read_bytes()
    tampered = bytes([original[0] ^ 0xFF]) + original[1:]
    target.write_bytes(tampered)

    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
    )
    assert code == 1
    assert "sha256 mismatch" in capsys.readouterr().err

    # Restore file, then inject traversal key into manifest.json.
    target.write_bytes(original)
    manifest_path = cat_out / "catalogue" / "sha-002" / "manifest.json"
    manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    manifest["files"][0]["key"] = "catalogue/sha-002/../../evil.gz"
    manifest_path.write_text(json.dumps(manifest), encoding="utf-8")

    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
    )
    assert code == 1
    assert "unsafe path segment" in capsys.readouterr().err


def test_upload_catalogue_detects_uncompressed_sha256_size_and_corrupt_gzip(
    tmp_path: Path, capsys,
):
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    _write_synthetic_export_dir(api_dir, include_successor=False)
    cat_out = tmp_path / "cat"
    vendor.write_catalogue_export(api_dir, cat_out, "sha-uncomp")
    manifest_path = cat_out / "catalogue" / "sha-uncomp" / "manifest.json"
    original_manifest = manifest_path.read_text(encoding="utf-8")

    # 1. Tampered uncompressed_sha256 must be rejected even when compressed sha256 matches.
    bad_sha = json.loads(original_manifest)
    bad_sha["files"][0]["uncompressed_sha256"] = "0" * 64
    manifest_path.write_text(json.dumps(bad_sha), encoding="utf-8")
    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
    )
    assert code == 1
    assert "uncompressed_sha256 mismatch" in capsys.readouterr().err

    # 2. Tampered uncompressed_bytes must be rejected.
    bad_len = json.loads(original_manifest)
    bad_len["files"][0]["uncompressed_bytes"] += 1
    manifest_path.write_text(json.dumps(bad_len), encoding="utf-8")
    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
    )
    assert code == 1
    assert "uncompressed_bytes mismatch" in capsys.readouterr().err

    # 3. Corrupt gzip bytes must be rejected even if compressed sha256/size are forged.
    corrupt_bytes = b"not-a-valid-gzip-stream"
    first_rel = json.loads(original_manifest)["files"][0]["rel_path"]
    (cat_out / "catalogue" / "sha-uncomp" / first_rel).write_bytes(corrupt_bytes)
    forged = json.loads(original_manifest)
    forged["files"][0]["compressed_bytes"] = len(corrupt_bytes)
    forged["files"][0]["sha256"] = hashlib.sha256(corrupt_bytes).hexdigest()
    manifest_path.write_text(json.dumps(forged), encoding="utf-8")
    code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue", "--dry-run"],
    )
    assert code == 1
    assert "invalid gzip stream" in capsys.readouterr().err


# ---------------------------------------------------------------------------
# 7. End-to-end Default.fetch() wiring with R2 CATALOGUE (no bundled_data)
# ---------------------------------------------------------------------------


def test_default_fetch_end_to_end_reads_from_r2_catalogue_and_fails_closed(entry, monkeypatch):  # noqa: F811
    from decision.snapshot import SnapshotInputs, build_snapshot
    from tests.snapshot_records import SOURCES, fact, model, offering

    # Load a fresh entry module with NO bundled_data module and NO manual _catalogue_env.
    monkeypatch.delitem(sys.modules, "bundled_data", raising=False)
    spec = importlib.util.spec_from_file_location(
        "r2_e2e_entry", entry.__file__,
    )
    entry_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(entry_mod)
    assert entry_mod._has_bundled_data() is False
    assert getattr(entry_mod, "_catalogue_env", None) is None

    http_calls: list[str] = []

    async def fail_fetch(url, *args, **kwargs):
        http_calls.append(str(url))
        raise AssertionError(f"R2-backed Worker attempted HTTP fetch to {url}")

    monkeypatch.setattr(entry_mod, "fetch", fail_fetch)

    key = "wave6c-e2e-snapshot-key"
    snap_models = [
        model(
            "acme/m1",
            facts=[
                fact("model", "acme/m1", "model.context_window", 128_000),
                fact("model", "acme/m1", "model.max_output_tokens", 8_000),
            ],
        ),
    ]
    snap_offerings = [
        offering(
            "acme/m1",
            "acme",
            facts=[fact("offering", "acme/acme/m1/global/standard", "offering.price.input", 1.0)],
        ),
    ]
    built = build_snapshot(
        SnapshotInputs(models=snap_models, offerings=snap_offerings, sources=SOURCES),
    )
    snap_gz = built.to_bytes(key=key, ed25519_signer=None)

    vocab_payload = {
        "snapshot": built.snapshot_id,
        "facets": [],
        "domains": [],
        "templates": [],
        "models": {"acme/m1": {"id": "acme/m1", "display_name": "M1"}},
        "estate": {},
    }
    from tests.test_rank_worker import _guided_export

    rank_payload = _guided_export()
    rank_payload["build"]["commit"] = "e2e-r2"
    hw_payload = {"hardware": [{"id": "gpu-1", "name": "GPU 1"}]}
    policy_payload = {
        "build": {"commit": "e2e-r2"},
        "models": [
            {
                "model_id": "acme/m1",
                "display_name": "M1",
                "provider": "acme",
                "primary_provider": {"slug": "acme", "data_residency_disclosure": "none"},
            },
        ],
    }

    ver = "e2e-v1"
    bucket = _FakeBucket({
        f"catalogue/{ver}/decision/snapshot.json.gz.gz": _FakeR2Object(
            gzip.compress(snap_gz, mtime=0), http_etag='"snap-e2e"',
        ),
        f"catalogue/{ver}/decision/vocabulary.json.gz": _FakeR2Object(
            gzip.compress(json.dumps(vocab_payload).encode(), mtime=0), http_etag='"vocab-e2e"',
        ),
        f"catalogue/{ver}/rank/candidates.json.gz": _FakeR2Object(
            gzip.compress(json.dumps(rank_payload).encode(), mtime=0), http_etag='"rank-e2e"',
        ),
        f"catalogue/{ver}/rank/hardware.json.gz": _FakeR2Object(
            gzip.compress(json.dumps(hw_payload).encode(), mtime=0), http_etag='"hw-e2e"',
        ),
        f"catalogue/{ver}/policy/catalogue.json.gz": _FakeR2Object(
            gzip.compress(json.dumps(policy_payload).encode(), mtime=0), http_etag='"policy-e2e"',
        ),
    })

    worker = entry_mod.Default()
    worker.env = _entry_env(
        ACCESS_ENFORCED="false",
        X402_ENABLED="false",
        MODELSPEC_SNAPSHOT_KEY=key,
        BUILD_COMMIT="e2e-r2",
        CATALOGUE=bucket,
        CATALOGUE_VERSION=ver,
    )

    # 1. All 4 real endpoints succeed exclusively via env.CATALOGUE.
    decide_resp = asyncio.run(
        worker.fetch(_Req("/v1/decide", {
            "spec_version": 1,
            "snapshot": "latest",
            "optimize": {"min": "offering.price.input"},
            "limit": 1,
            "explain": "none",
        }))
    )
    assert decide_resp.status == 200, decide_resp.body
    assert decide_resp.json()["snapshot"] == built.snapshot_id

    vocab_resp = asyncio.run(worker.fetch(_Req("/v1/vocabulary", method="GET")))
    assert vocab_resp.status == 200, vocab_resp.body
    assert vocab_resp.json()["snapshot"] == built.snapshot_id

    model_resp = asyncio.run(worker.fetch(_Req("/v1/models/acme/m1", method="GET")))
    assert model_resp.status == 200, model_resp.body
    assert model_resp.json()["model_id"] == "acme/m1"
    assert model_resp.json()["snapshot"] == built.snapshot_id

    rank_resp = asyncio.run(worker.fetch(_Req("/v1/rank", {"use_case": "coding", "limit": 5})))
    assert rank_resp.status == 200, rank_resp.body
    assert rank_resp.json()["result"][0]["model_id"] == "acme/guided"

    policy_resp = asyncio.run(
        worker.fetch(_Req("/v1/policy-check", {"policy": {"commercial_use": {"required": True}}}))
    )
    assert policy_resp.status == 200, policy_resp.body

    unknown_resp = asyncio.run(worker.fetch(_Req("/v1/unknown", method="GET")))
    assert unknown_resp.status == 404
    assert "GET /v1/vocabulary" in unknown_resp.json()["error"]["accepted"]
    assert "GET /v1/models/{model_id}" in unknown_resp.json()["error"]["accepted"]

    assert http_calls == []
    assert catalogue_store.active_env() is None

    # 2. Missing objects in a bound R2 bucket fail closed (never hit public HTTP).
    entry_mod._decision_holders.clear()
    entry_mod._cache.update({"at": 0.0, "candidates": None, "hardware": None, "prepared": None, "error": None})
    entry_mod._policy_cache.update({"at": 0.0, "catalogue": None, "error": None})
    catalogue_store.clear_cache()

    empty_worker = entry_mod.Default()
    empty_worker.env = _entry_env(
        ACCESS_ENFORCED="false",
        X402_ENABLED="false",
        MODELSPEC_SNAPSHOT_KEY=key,
        BUILD_COMMIT="e2e-empty",
        CATALOGUE=_FakeBucket({}),
        CATALOGUE_VERSION="e2e-empty",
    )

    r_decide = asyncio.run(
        empty_worker.fetch(_Req("/v1/decide", {
            "spec_version": 1,
            "snapshot": "latest",
            "optimize": {"min": "offering.price.input"},
            "limit": 1,
            "explain": "none",
        }))
    )
    assert r_decide.status == 503

    r_vocab = asyncio.run(empty_worker.fetch(_Req("/v1/vocabulary", method="GET")))
    assert r_vocab.status == 503

    r_rank = asyncio.run(empty_worker.fetch(_Req("/v1/rank", {"use_case": "coding", "limit": 5})))
    assert r_rank.status == 502

    r_policy = asyncio.run(
        empty_worker.fetch(_Req("/v1/policy-check", {"policy": {"commercial_use": {"required": True}}}))
    )
    assert r_policy.status == 502

    assert http_calls == []
    assert catalogue_store.active_env() is None


def test_upload_catalogue_executes_wrangler_r2_put_with_manifest_last(tmp_path: Path):
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    _write_synthetic_export_dir(api_dir, include_successor=False)
    cat_out = tmp_path / "cat"
    vendor.write_catalogue_export(api_dir, cat_out, "sha-003")

    calls: list[list[str]] = []

    def fake_runner(cmd, check=False):
        calls.append(cmd)
        return SimpleNamespace(returncode=0)

    code = upload_catalogue.main(
        [
            "--catalogue-dir", str(cat_out),
            "--bucket", "modelspec-catalogue",
            "--version", "sha-003",
            "--remote",
        ],
        runner=fake_runner,
    )
    assert code == 0
    assert len(calls) == 6
    for cmd in calls[:-1]:
        assert cmd[:5] == ["npx", "wrangler", "r2", "object", "put"]
        assert "--content-type" in cmd
        assert cmd[cmd.index("--content-type") + 1] == "application/gzip"
        assert "--remote" in cmd
    assert calls[-1][5] == "modelspec-catalogue/catalogue/sha-003/manifest.json"
    assert calls[-1][cmd.index("--content-type") + 1] == "application/json"

    # Aborts before uploading manifest.json if a data object fails.
    failed_calls: list[list[str]] = []

    def failing_runner(cmd, check=False):
        failed_calls.append(cmd)
        return SimpleNamespace(returncode=2 if len(failed_calls) == 2 else 0)

    fail_code = upload_catalogue.main(
        ["--catalogue-dir", str(cat_out), "--bucket", "modelspec-catalogue"],
        runner=failing_runner,
    )
    assert fail_code == 2
    assert len(failed_calls) == 2
    assert all(not c[5].endswith("manifest.json") for c in failed_calls)


# ---------------------------------------------------------------------------
# 6. measure_memory.cjs resolveR2Catalogue helper
# ---------------------------------------------------------------------------


def test_measure_memory_resolves_r2_catalogue_directory(tmp_path: Path):
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node is required for measure_memory.cjs tests")
    vendor = _load_vendor()
    api_dir = tmp_path / "api"
    _write_synthetic_export_dir(api_dir, include_successor=False)
    cat_out = tmp_path / "cat"
    vendor.write_catalogue_export(api_dir, cat_out, "probe-v1")

    program = """
const assert = require('node:assert/strict');
const { resolveR2Catalogue } = require('./api/worker/measure_memory.cjs');
const root = resolveR2Catalogue(process.argv[1]);
assert.equal(root.version, 'probe-v1');
assert.equal(root.mountPoint, '/r2');
const direct = resolveR2Catalogue(process.argv[2]);
assert.equal(direct.version, 'probe-v1');
assert.equal(direct.mountPoint, '/r2/catalogue/probe-v1');
"""
    result = subprocess.run(
        [node, "-e", program, str(cat_out), str(cat_out / "catalogue" / "probe-v1")],
        cwd=REPO_ROOT, capture_output=True, text=True, check=False,
    )
    assert result.returncode == 0, result.stderr
