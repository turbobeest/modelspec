"""Verify and upload a versioned Worker catalogue export to Cloudflare R2 (MODEL-680).

Reads ``manifest.json`` produced by ``api/worker/vendor.py --catalogue-out``,
verifies every ``.gz`` object's SHA-256 and byte length against the manifest,
and either prints the upload plan (``--dry-run``) or uploads every object via
``npx wrangler r2 object put`` with ``manifest.json`` written last.
"""

from __future__ import annotations

import argparse
import gzip
import hashlib
import io
import json
import re
import subprocess
import sys
import zlib
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

KEY_PREFIX = "catalogue"
MANIFEST_NAME = "manifest.json"
GZIP_CONTENT_TYPE = "application/gzip"
JSON_CONTENT_TYPE = "application/json"

_VERSION_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")
_BUCKET_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,62}$")


class CatalogueUploadError(RuntimeError):
    """Raised when a catalogue manifest or object fails integrity validation."""


@dataclass(frozen=True)
class UploadItem:
    key: str
    local_path: Path
    compressed_bytes: int
    sha256: str
    content_type: str


def _validate_version(version: str) -> str:
    if not isinstance(version, str) or not version or version in (".", ".."):
        raise CatalogueUploadError(f"invalid catalogue version: {version!r}")
    if not _VERSION_RE.fullmatch(version):
        raise CatalogueUploadError(f"invalid catalogue version: {version!r}")
    return version


def _validate_bucket(bucket: str) -> str:
    if not isinstance(bucket, str) or not _BUCKET_RE.fullmatch(bucket):
        raise CatalogueUploadError(f"invalid R2 bucket name: {bucket!r}")
    return bucket


def resolve_version_dir(catalogue_dir: Path, version: str | None = None) -> Path:
    """Locate ``<catalogue_dir>/catalogue/<version>`` (or ``<catalogue_dir>`` directly)."""
    root = catalogue_dir.resolve()
    if not root.is_dir():
        raise CatalogueUploadError(f"catalogue directory does not exist: {catalogue_dir}")
    if version is not None:
        validated = _validate_version(version)
        nested = root / KEY_PREFIX / validated
        if (nested / MANIFEST_NAME).is_file():
            return nested
        if (root / MANIFEST_NAME).is_file():
            return root
        raise CatalogueUploadError(
            f"manifest not found for version {validated!r} under {catalogue_dir}"
        )
    if (root / MANIFEST_NAME).is_file():
        return root
    prefix_dir = root / KEY_PREFIX
    if not prefix_dir.is_dir():
        raise CatalogueUploadError(f"no {MANIFEST_NAME} or {KEY_PREFIX}/ found under {catalogue_dir}")
    candidates = sorted(
        path.parent
        for path in prefix_dir.glob(f"*/{MANIFEST_NAME}")
        if path.is_file()
    )
    if len(candidates) == 1:
        return candidates[0]
    if not candidates:
        raise CatalogueUploadError(f"no catalogue versions found under {prefix_dir}")
    names = ", ".join(path.name for path in candidates)
    raise CatalogueUploadError(
        f"multiple catalogue versions found under {prefix_dir} ({names}); pass --version"
    )


def _safe_relative_path(version_dir: Path, key: str, expected_prefix: str) -> Path:
    if not isinstance(key, str) or not key.startswith(expected_prefix):
        raise CatalogueUploadError(f"manifest key {key!r} does not start with {expected_prefix!r}")
    rel = key[len(expected_prefix):]
    if not rel or rel.startswith("/") or rel.endswith("/") or "\\" in rel or "\x00" in rel:
        raise CatalogueUploadError(f"unsafe manifest key: {key!r}")
    segments = rel.split("/")
    if any(seg in ("", ".", "..") for seg in segments):
        raise CatalogueUploadError(f"unsafe path segment in manifest key: {key!r}")
    resolved_root = version_dir.resolve()
    target = (resolved_root / rel).resolve()
    if resolved_root not in target.parents:
        raise CatalogueUploadError(f"manifest key escapes catalogue directory: {key!r}")
    return target


def verify_manifest(
    version_dir: Path, *, expected_version: str | None = None,
) -> tuple[dict[str, Any], list[UploadItem]]:
    """Load ``manifest.json`` and verify every ``.gz`` file's size and SHA-256."""
    manifest_path = version_dir / MANIFEST_NAME
    if not manifest_path.is_file():
        raise CatalogueUploadError(f"missing {MANIFEST_NAME} in {version_dir}")
    manifest_bytes = manifest_path.read_bytes()
    try:
        manifest = json.loads(manifest_bytes.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError) as exc:
        raise CatalogueUploadError(f"invalid {MANIFEST_NAME}: {exc}") from exc
    if not isinstance(manifest, dict):
        raise CatalogueUploadError(f"{MANIFEST_NAME} must be a JSON object")

    version = _validate_version(str(manifest.get("version") or ""))
    if expected_version is not None:
        wanted = _validate_version(expected_version)
        if version != wanted:
            raise CatalogueUploadError(
                f"manifest version {version!r} does not match --version {wanted!r}"
            )
    files = manifest.get("files")
    if not isinstance(files, list) or not files:
        raise CatalogueUploadError(f"{MANIFEST_NAME} has no files entries")

    expected_prefix = f"{KEY_PREFIX}/{version}/"
    seen_keys: set[str] = set()
    items: list[UploadItem] = []
    for entry in files:
        if not isinstance(entry, dict):
            raise CatalogueUploadError(f"invalid file entry in {MANIFEST_NAME}")
        key = entry.get("key")
        expected_sha = entry.get("sha256")
        expected_size = entry.get("compressed_bytes")
        expected_uncompressed_sha = entry.get("uncompressed_sha256")
        expected_uncompressed_size = entry.get("uncompressed_bytes")
        if not isinstance(expected_sha, str) or len(expected_sha) != 64:
            raise CatalogueUploadError(f"invalid sha256 for {key!r} in {MANIFEST_NAME}")
        if not isinstance(expected_size, int) or expected_size < 0:
            raise CatalogueUploadError(f"invalid compressed_bytes for {key!r} in {MANIFEST_NAME}")
        if not isinstance(expected_uncompressed_sha, str) or len(expected_uncompressed_sha) != 64:
            raise CatalogueUploadError(
                f"invalid uncompressed_sha256 for {key!r} in {MANIFEST_NAME}"
            )
        if not isinstance(expected_uncompressed_size, int) or expected_uncompressed_size < 0:
            raise CatalogueUploadError(
                f"invalid uncompressed_bytes for {key!r} in {MANIFEST_NAME}"
            )
        if key in seen_keys:
            raise CatalogueUploadError(f"duplicate manifest key: {key!r}")
        local_path = _safe_relative_path(version_dir, str(key), expected_prefix)
        if not local_path.is_file():
            raise CatalogueUploadError(f"missing catalogue object {local_path} for key {key!r}")
        raw = local_path.read_bytes()
        if len(raw) != expected_size:
            raise CatalogueUploadError(
                f"size mismatch for {key}: expected {expected_size} bytes, got {len(raw)}"
            )
        actual_sha = hashlib.sha256(raw).hexdigest()
        if actual_sha != expected_sha:
            raise CatalogueUploadError(
                f"sha256 mismatch for {key}: expected {expected_sha}, got {actual_sha}"
            )
        uncompressed_hasher = hashlib.sha256()
        uncompressed_size = 0
        try:
            with gzip.GzipFile(fileobj=io.BytesIO(raw), mode="rb") as handle:
                while True:
                    chunk = handle.read(65536)
                    if not chunk:
                        break
                    uncompressed_hasher.update(chunk)
                    uncompressed_size += len(chunk)
        except (OSError, EOFError, zlib.error) as exc:
            raise CatalogueUploadError(f"invalid gzip stream for {key}: {exc}") from exc
        if uncompressed_size != expected_uncompressed_size:
            raise CatalogueUploadError(
                f"uncompressed_bytes mismatch for {key}: expected {expected_uncompressed_size} "
                f"bytes, got {uncompressed_size}"
            )
        actual_uncompressed_sha = uncompressed_hasher.hexdigest()
        if actual_uncompressed_sha != expected_uncompressed_sha:
            raise CatalogueUploadError(
                f"uncompressed_sha256 mismatch for {key}: expected {expected_uncompressed_sha}, "
                f"got {actual_uncompressed_sha}"
            )
        seen_keys.add(str(key))
        items.append(
            UploadItem(
                key=str(key),
                local_path=local_path,
                compressed_bytes=len(raw),
                sha256=actual_sha,
                content_type=GZIP_CONTENT_TYPE,
            )
        )

    # Upload manifest.json last so an interrupted run never advertises a partial set.
    items.append(
        UploadItem(
            key=f"{expected_prefix}{MANIFEST_NAME}",
            local_path=manifest_path.resolve(),
            compressed_bytes=len(manifest_bytes),
            sha256=hashlib.sha256(manifest_bytes).hexdigest(),
            content_type=JSON_CONTENT_TYPE,
        )
    )
    return manifest, items


def put_command(bucket: str, item: UploadItem, *, remote: bool = False) -> list[str]:
    """Build the ``npx wrangler r2 object put`` argv for one catalogue item."""
    validated_bucket = _validate_bucket(bucket)
    command = [
        "npx",
        "wrangler",
        "r2",
        "object",
        "put",
        f"{validated_bucket}/{item.key}",
        "--file",
        str(item.local_path),
        "--content-type",
        item.content_type,
    ]
    if remote:
        command.append("--remote")
    return command


def upload_items(
    bucket: str,
    items: list[UploadItem],
    *,
    dry_run: bool = False,
    remote: bool = False,
    runner: Callable[..., Any] = subprocess.run,
) -> int:
    """Print the upload plan (``--dry-run``) or execute ``wrangler r2 object put``."""
    validated_bucket = _validate_bucket(bucket)
    total_bytes = sum(item.compressed_bytes for item in items)
    if dry_run:
        for item in items:
            print(
                f"DRY-RUN {validated_bucket}/{item.key} "
                f"compressed_bytes={item.compressed_bytes} sha256={item.sha256}"
            )
        print(f"dry-run complete: {len(items)} objects, {total_bytes} bytes verified")
        return 0
    for item in items:
        cmd = put_command(validated_bucket, item, remote=remote)
        result = runner(cmd, check=False)
        if result.returncode != 0:
            print(
                f"error: upload failed for {item.key} (exit {result.returncode})",
                file=sys.stderr,
            )
            return int(result.returncode)
    print(f"uploaded {len(items)} objects ({total_bytes} bytes) to {validated_bucket}")
    return 0


def main(
    argv: list[str] | None = None,
    *,
    runner: Callable[..., Any] = subprocess.run,
) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--catalogue-dir",
        required=True,
        type=Path,
        help="Root directory passed to vendor.py --catalogue-out (or version subdir).",
    )
    parser.add_argument(
        "--bucket",
        required=True,
        help="Target Cloudflare R2 bucket name.",
    )
    parser.add_argument(
        "--version",
        default=None,
        help="Catalogue version directory name (required when multiple exist).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Verify manifest and object SHA-256 digests and print the upload plan only.",
    )
    parser.add_argument(
        "--remote",
        action="store_true",
        help="Pass --remote to wrangler r2 object put.",
    )
    args = parser.parse_args(argv)
    try:
        _validate_bucket(args.bucket)
        version_dir = resolve_version_dir(args.catalogue_dir, args.version)
        _manifest, items = verify_manifest(version_dir, expected_version=args.version)
    except CatalogueUploadError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 1
    return upload_items(
        args.bucket,
        items,
        dry_run=args.dry_run,
        remote=args.remote,
        runner=runner,
    )


if __name__ == "__main__":
    raise SystemExit(main())
