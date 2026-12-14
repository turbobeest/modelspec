"""Lazy R2 ``CATALOGUE`` loader and bounded isolate cache (MODEL-680).

Reads versioned, gzipped private catalogue exports from Cloudflare R2 instead
of embedding base64 blobs inside ``bundled_data.py``. Objects are addressed
deterministically by deployment version:

    catalogue/{version}/{rel_path}.gz
    catalogue/{version}/manifest.json

where ``version`` comes from ``env.CATALOGUE_VERSION`` or ``env.BUILD_COMMIT``.

Memory discipline (MODEL-417 / MODEL-680):
- Decompression uses ``gzip.GzipFile`` so streaming callers (``stream=True``)
  never hold a full uncompressed export beside its parsed structures.
- An optional isolate-scoped bounded LRU cache defaults to a single active
  compressed slice (``max_entries=1``) so repeated reads of one export hit RAM
  without keeping every unused export resident simultaneously.
- Fail-closed contract: when ``CATALOGUE`` is bound and a version is configured,
  a missing object returns ``(True, None)`` (or HTTP 404 for conditional reads)
  and never falls back to public HTTP fetches. When ``CATALOGUE`` is unbound,
  every reader returns ``(False, ...)`` for zero-change passthrough to
  ``bundled_data`` / HTTP.
"""

from __future__ import annotations

import gzip
import hashlib
import inspect
import json
import re
from collections import OrderedDict
from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass
from io import BytesIO
from typing import Any, BinaryIO
from urllib.parse import urlparse

import kv_value

CATALOGUE_BINDING = "CATALOGUE"
KEY_PREFIX = "catalogue"
MANIFEST_NAME = "manifest.json"
VERSION_ENV_VARS = ("CATALOGUE_VERSION", "BUILD_COMMIT")

#: Single-active-slice default keeps repeated reads fast without retaining every
#: export blob simultaneously inside Cloudflare's 128 MiB isolate limit.
DEFAULT_MAX_ENTRIES = 1
DEFAULT_MAX_BYTES = 8 * 1024 * 1024

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_API_PREFIX = "/api/"

_ACTIVE_ENV: ContextVar[Any] = ContextVar("catalogue_store_active_env", default=None)


@dataclass(frozen=True)
class _CacheEntry:
    compressed: bytes
    etag: str | None


class CatalogueCache:
    """Bounded LRU cache storing compressed ``.gz`` payloads by ``(version, key)``."""

    def __init__(
        self,
        *,
        max_entries: int = DEFAULT_MAX_ENTRIES,
        max_bytes: int = DEFAULT_MAX_BYTES,
    ) -> None:
        self.max_entries = max(0, int(max_entries))
        self.max_bytes = max(0, int(max_bytes))
        self._entries: OrderedDict[tuple[str, str], _CacheEntry] = OrderedDict()
        self.total_bytes = 0
        self.hits = 0
        self.misses = 0
        self.evictions = 0

    def __len__(self) -> int:
        return len(self._entries)

    def get(self, cache_key: tuple[str, str]) -> _CacheEntry | None:
        entry = self._entries.get(cache_key)
        if entry is None:
            self.misses += 1
            return None
        self._entries.move_to_end(cache_key)
        self.hits += 1
        return entry

    def store(self, cache_key: tuple[str, str], compressed: bytes, etag: str | None) -> None:
        existing = self._entries.pop(cache_key, None)
        if existing is not None:
            self.total_bytes -= len(existing.compressed)
        size = len(compressed)
        if self.max_entries <= 0 or self.max_bytes <= 0 or size > self.max_bytes:
            return
        while self._entries and (
            len(self._entries) >= self.max_entries
            or self.total_bytes + size > self.max_bytes
        ):
            _, evicted = self._entries.popitem(last=False)
            self.total_bytes -= len(evicted.compressed)
            self.evictions += 1
        self._entries[cache_key] = _CacheEntry(compressed=compressed, etag=etag)
        self.total_bytes += size

    def clear(self) -> None:
        self._entries.clear()
        self.total_bytes = 0
        self.hits = 0
        self.misses = 0
        self.evictions = 0


_DEFAULT_CACHE = CatalogueCache()


def default_cache() -> CatalogueCache:
    """Return the isolate-scoped default bounded slice cache."""
    return _DEFAULT_CACHE


def clear_cache() -> None:
    """Drop every entry from the default isolate cache."""
    _DEFAULT_CACHE.clear()


def active_env() -> Any:
    """Return the request-scoped env bound via :func:`use_env`, if any."""
    return _ACTIVE_ENV.get()


@contextmanager
def use_env(env: Any) -> Iterator[Any]:
    """Temporarily bind ``env`` in the current async context for export helpers."""
    token = _ACTIVE_ENV.set(env)
    try:
        yield env
    finally:
        _ACTIVE_ENV.reset(token)


def catalogue_bucket(env: Any) -> Any:
    """Return the bound R2 ``CATALOGUE`` bucket from ``env``, or ``None``."""
    if env is None:
        return None
    bucket = getattr(env, CATALOGUE_BINDING, None)
    return None if kv_value.absent(bucket) else bucket


def catalogue_version(env: Any) -> str | None:
    """Resolve the active catalogue version from ``CATALOGUE_VERSION`` or ``BUILD_COMMIT``."""
    if env is None:
        return None
    for name in VERSION_ENV_VARS:
        raw = getattr(env, name, None)
        if kv_value.absent(raw):
            continue
        text = str(raw).strip()
        if text:
            return text
    return None


def is_configured(env: Any) -> bool:
    """True when ``env`` has both a ``CATALOGUE`` binding and a non-empty version."""
    return catalogue_bucket(env) is not None and catalogue_version(env) is not None


def _validate_version(version: str) -> str:
    if not isinstance(version, str) or not version:
        raise ValueError("catalogue version must be a non-empty string")
    if version in (".", "..") or not _VERSION_RE.fullmatch(version):
        raise ValueError(f"invalid catalogue version: {version!r}")
    return version


def manifest_key(version: str) -> str:
    """Return ``catalogue/{version}/manifest.json`` after validating ``version``."""
    return f"{KEY_PREFIX}/{_validate_version(version)}/{MANIFEST_NAME}"


def object_key(path: str, version: str) -> str:
    """Map an ``/api/...`` export path to ``catalogue/{version}/{rel_path}.gz``.

    Rejects empty paths, non-``/api/`` paths, query/fragment suffixes,
    backslashes, NUL bytes, empty segments, and ``.`` / ``..`` traversal.
    """
    validated_version = _validate_version(version)
    if not isinstance(path, str) or not path:
        raise ValueError("export path must be a non-empty string")
    if path != path.strip() or "\x00" in path or "\\" in path or "?" in path or "#" in path:
        raise ValueError(f"invalid export path: {path!r}")
    if not path.startswith(_API_PREFIX):
        raise ValueError(f"export path must start with {_API_PREFIX!r}: {path!r}")
    rel = path[len(_API_PREFIX):]
    if not rel or rel.endswith("/"):
        raise ValueError(f"export path has no relative target: {path!r}")
    segments = rel.split("/")
    for segment in segments:
        if not segment or segment in (".", "..") or any(ord(ch) < 0x20 for ch in segment):
            raise ValueError(f"unsafe export path segment in {path!r}")
    return f"{KEY_PREFIX}/{validated_version}/{'/'.join(segments)}.gz"


def _normalize_export_path(url_or_path: str) -> str:
    if not isinstance(url_or_path, str) or not url_or_path:
        raise ValueError("export path must be a non-empty string")
    if url_or_path.startswith(("http://", "https://")):
        parsed = urlparse(url_or_path)
        if not parsed.netloc:
            raise ValueError(f"invalid export URL: {url_or_path!r}")
        return parsed.path
    return url_or_path


async def _maybe_await(value: Any) -> Any:
    return await value if inspect.isawaitable(value) else value


def _to_bytes(value: Any) -> bytes:
    if isinstance(value, bytes):
        return value
    if isinstance(value, (bytearray, memoryview)):
        return bytes(value)
    to_bytes = getattr(value, "to_bytes", None)
    if callable(to_bytes):
        return bytes(to_bytes())
    try:  # pragma: no cover - Pyodide runtime ArrayBuffer conversion
        from js import Uint8Array  # type: ignore[import-not-found]
    except ImportError:
        Uint8Array = None
    if Uint8Array is not None:
        try:  # pragma: no cover - Pyodide runtime ArrayBuffer conversion
            return bytes(Uint8Array.new(value).to_py())
        except (AttributeError, TypeError, ValueError):
            pass
    to_py = getattr(value, "to_py", None)
    if callable(to_py):
        return bytes(to_py())
    return bytes(value)


async def _read_r2_body(obj: Any) -> bytes:
    """Extract raw object bytes from a Pyodide ``R2ObjectBody`` or Python mock."""
    if isinstance(obj, (bytes, bytearray, memoryview)):
        return bytes(obj)
    array_buffer = getattr(obj, "arrayBuffer", None)
    if callable(array_buffer):
        return _to_bytes(await _maybe_await(array_buffer()))
    read_bytes = getattr(obj, "bytes", None)
    if callable(read_bytes):
        return _to_bytes(await _maybe_await(read_bytes()))
    body = getattr(obj, "body", None)
    if not kv_value.absent(body):
        if isinstance(body, (bytes, bytearray, memoryview)):
            return bytes(body)
        body_read = getattr(body, "read", None)
        if callable(body_read):
            return _to_bytes(await _maybe_await(body_read()))
    direct_read = getattr(obj, "read", None)
    if callable(direct_read):
        return _to_bytes(await _maybe_await(direct_read()))
    raise TypeError(f"unsupported R2 object type: {type(obj).__name__}")


def _extract_etag(obj: Any) -> str | None:
    for attr in ("httpEtag", "etag"):
        raw = getattr(obj, attr, None)
        if callable(raw) or kv_value.absent(raw):
            continue
        text = str(raw).strip()
        if text:
            return text
    return None


def _decompress(compressed: bytes, *, stream: bool) -> bytes | BinaryIO:
    handle = gzip.GzipFile(fileobj=BytesIO(compressed), mode="rb")
    if stream:
        return handle
    with handle:
        return handle.read()


def _select_cache(cache: CatalogueCache | bool | None) -> CatalogueCache | None:
    if cache is False:
        return None
    if cache is None or cache is True:
        return _DEFAULT_CACHE
    return cache


async def read_catalogue(
    env: Any,
    path: str,
    *,
    stream: bool = False,
    cache: CatalogueCache | bool | None = None,
) -> tuple[bool, bytes | BinaryIO | None]:
    """Read an export from R2 ``CATALOGUE`` when bound and versioned.

    Returns ``(False, None)`` when ``CATALOGUE`` is unbound or unversioned so
    callers fall through cleanly to ``bundled_data`` / HTTP. Returns
    ``(True, payload_or_stream)`` when configured, or ``(True, None)`` if the
    object is missing (fail-closed).
    """
    bucket = catalogue_bucket(env)
    version = catalogue_version(env)
    if bucket is None or version is None:
        return False, None

    key = object_key(_normalize_export_path(path), version)
    cache_key = (version, key)
    active_cache = _select_cache(cache)
    if active_cache is not None:
        cached = active_cache.get(cache_key)
        if cached is not None:
            return True, _decompress(cached.compressed, stream=stream)

    obj = await _maybe_await(bucket.get(key))
    if kv_value.absent(obj):
        return True, None
    compressed = await _read_r2_body(obj)
    etag = _extract_etag(obj)
    if active_cache is not None:
        active_cache.store(cache_key, compressed, etag)
    return True, _decompress(compressed, stream=stream)


async def fetch_catalogue(
    env: Any,
    path: str,
    *,
    if_none_match: str | None = None,
    cache: CatalogueCache | bool | None = None,
) -> tuple[bool, int, str | None, bytes | None]:
    """Conditional GET against R2 ``CATALOGUE`` for ``snapshot_fetcher``.

    Returns ``(configured, status, etag, body)``. When ``configured`` is
    ``False``, callers fall through to ``bundled_data`` / HTTP. When
    ``configured`` is ``True``, status is ``200``, ``304``, or ``404``.
    """
    bucket = catalogue_bucket(env)
    version = catalogue_version(env)
    if bucket is None or version is None:
        return False, 0, None, None

    key = object_key(_normalize_export_path(path), version)
    cache_key = (version, key)
    active_cache = _select_cache(cache)
    if active_cache is not None:
        cached = active_cache.get(cache_key)
        if cached is not None:
            if cached.etag is not None and if_none_match is not None and cached.etag == if_none_match:
                return True, 304, cached.etag, None
            raw = _decompress(cached.compressed, stream=False)
            assert isinstance(raw, bytes)
            tag = cached.etag or hashlib.sha256(raw).hexdigest()
            if if_none_match is not None and tag == if_none_match:
                return True, 304, tag, None
            return True, 200, tag, raw

    obj = await _maybe_await(bucket.get(key))
    if kv_value.absent(obj):
        return True, 404, None, None
    obj_etag = _extract_etag(obj)
    if obj_etag is not None and if_none_match is not None and obj_etag == if_none_match:
        return True, 304, obj_etag, None
    compressed = await _read_r2_body(obj)
    raw = _decompress(compressed, stream=False)
    assert isinstance(raw, bytes)
    tag = obj_etag or hashlib.sha256(raw).hexdigest()
    if active_cache is not None:
        active_cache.store(cache_key, compressed, tag)
    if if_none_match is not None and tag == if_none_match:
        return True, 304, tag, None
    return True, 200, tag, raw


async def read_manifest(env: Any) -> tuple[bool, dict[str, Any] | None]:
    """Read and decode ``catalogue/{version}/manifest.json`` from R2 ``CATALOGUE``."""
    bucket = catalogue_bucket(env)
    version = catalogue_version(env)
    if bucket is None or version is None:
        return False, None
    obj = await _maybe_await(bucket.get(manifest_key(version)))
    if kv_value.absent(obj):
        return True, None
    raw = await _read_r2_body(obj)
    parsed = json.loads(raw.decode("utf-8"))
    if not isinstance(parsed, dict):
        raise RuntimeError("catalogue manifest is not a JSON object")
    return True, parsed
