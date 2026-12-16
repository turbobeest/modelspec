"""Isolate pytest workers from leaked process-wide CLI env."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

import pytest


def _tree_digest(root: Path) -> dict[str, str]:
    """Content digest of every file under ``root`` for tamper detection."""
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in sorted(root.rglob("*"))
        if path.is_file()
    }


def _set_tree_writable(root: Path, writable: bool) -> None:
    """Toggle write permission bits on every file and directory under ``root``."""
    if writable:
        for current, _, files in os.walk(root):
            cur = Path(current)
            cur.chmod(cur.stat().st_mode | 0o200)
            for name in files:
                path = cur / name
                path.chmod(path.stat().st_mode | 0o200)
    else:
        for current, _, files in os.walk(root, topdown=False):
            cur = Path(current)
            for name in files:
                path = cur / name
                path.chmod(path.stat().st_mode & ~0o222)
            cur.chmod(cur.stat().st_mode & ~0o222)


@pytest.fixture(scope="session")
def built_public_site(tmp_path_factory: pytest.TempPathFactory):
    """Read-only full public site built once per pytest worker session (MODEL-691).

    Tests that only inspect the standard public build share this tree instead of
    re-running ``pipeline.build`` from scratch. Tests that mutate outputs or
    exercise custom build flags must build into their own ``tmp_path``. After
    building, all write bits (``0o222``) are stripped recursively so any write
    attempt fails immediately with ``PermissionError``; teardown also verifies
    the SHA-256 digest before restoring ``u+w`` for temp-dir cleanup.
    """
    from pipeline import build as builder
    from pipeline import social_cards
    from tests.build_day import pinned_build_day

    repo_root = Path(__file__).resolve().parents[1]
    out = tmp_path_factory.mktemp("public-site")

    def refuse_renderer(*args: object, **kwargs: object) -> None:
        raise AssertionError("default public build must not launch the card renderer")

    with pytest.MonkeyPatch.context() as patch, pinned_build_day():
        for name in (
            "DATA_SPLIT_ENABLED",
            "MODELSPEC_DATA_DIR",
            "MODELSPEC_REQUIRE_DATA_DIR",
            "MODELSPEC_RENDER_SOCIAL_CARDS",
            "BLOG_ENABLED",
        ):
            patch.delenv(name, raising=False)
        patch.setattr(social_cards, "_render_jobs", refuse_renderer)
        assert builder.main(["--out", str(out), "--root", str(repo_root)]) == 0

    before = _tree_digest(out)
    _set_tree_writable(out, False)
    try:
        yield out
        assert _tree_digest(out) == before, "a test mutated the shared built_public_site fixture"
    finally:
        _set_tree_writable(out, True)


@pytest.fixture(autouse=True)
def _clear_modelspec_cache_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """A leftover MODELSPEC_CACHE would point another CLI test at the same snapshot.

    A leftover MODELSPEC_ARENA_REVISION would switch an unrelated refresh to
    latest. Tests that need the variable set it themselves.
    """
    monkeypatch.delenv("MODELSPEC_CACHE", raising=False)
    monkeypatch.delenv("MODELSPEC_ARENA_REVISION", raising=False)


@pytest.fixture(autouse=True)
def _clear_modelspec_data_dir_env(monkeypatch: pytest.MonkeyPatch):
    """A leaked MODELSPEC_DATA_DIR flips later tests into private mode (MODEL-510).

    Entry points that take a data directory set it for the length of the call;
    tests that need it set it themselves.
    """
    monkeypatch.delenv("MODELSPEC_DATA_DIR", raising=False)
    yield
    os.environ.pop("MODELSPEC_DATA_DIR", None)


@pytest.fixture
def private_mode_register(monkeypatch: pytest.MonkeyPatch, tmp_path_factory, _clear_modelspec_data_dir_env):
    """A held listing in a private build needs the terms register (MODEL-669). The private data
    checkout and the private recall job are in private mode by environment, so a test that reads
    held listings opts in: with ``private_data()`` true and no data directory named, it names a
    synthetic one that holds a one-line placeholder register. Public mode is untouched."""
    from schema import private_data

    if private_data() and not os.environ.get("MODELSPEC_DATA_DIR"):
        root = tmp_path_factory.mktemp("terms-register")
        (root / "registry").mkdir()
        (root / "registry" / "source-terms.json").write_text('{"terms-register.invalid": "restricts"}')
        monkeypatch.setenv("MODELSPEC_DATA_DIR", str(root))


@pytest.fixture(autouse=True)
def _no_live_cite_only_reads(monkeypatch: pytest.MonkeyPatch) -> None:
    """The refresh reads a cite-only board in memory (MODEL-482); a test never reaches the net.

    A test that serves a page replaces ``request_once`` itself.
    """
    from scripts import evidence_reread

    def offline(url: str):
        raise ConnectionError("the network is off in tests")

    monkeypatch.setattr(evidence_reread, "request_once", offline)


@pytest.fixture
def terms_register_present(monkeypatch, copy_store_terms_register):
    """``run`` stops without a source-terms register (MODEL-482). Test roots carry none,
    so a refresh test module opts in (``pytest.mark.usefixtures``) to a one-line register that
    holds back no host it reads. The suite as a whole does not get it."""
    from scripts import evidence_reread, refresh_leaderboards as refresh

    real = evidence_reread.load_terms
    monkeypatch.setattr(
        refresh, "load_terms", lambda root: real(root) or {"terms-register.invalid": "restricts"}
    )


@pytest.fixture
def copy_store_terms_register(monkeypatch: pytest.MonkeyPatch):
    """``CopyStore.put`` fails closed without a readable source-terms register (MODEL-694, A12/D2).

    Synthetic unit test modules that write retained copies without a private data checkout
    opt in via ``pytestmark = pytest.mark.usefixtures("copy_store_terms_register")`` (or pass
    an explicit ``terms=...`` register to ``CopyStore``). The suite as a whole does not get it.
    """
    from decision import sources

    original_init = sources.CopyStore.__init__

    def _init_with_synthetic_terms(self, root=None, *, terms=None):
        if terms is None and not os.environ.get("MODELSPEC_DATA_DIR", "").strip():
            terms = {"terms-register.invalid": "restricts"}
        original_init(self, root, terms=terms)

    monkeypatch.setattr(sources.CopyStore, "__init__", _init_with_synthetic_terms)


@pytest.fixture
def subscription_repository() -> Path:
    return Path(__file__).resolve().parents[1]


@pytest.fixture(scope="session")
def generated_pin_bytes():
    from pipeline.agent_copy import cli_bundle, render
    from qa.contracts import capture_tools

    return {
        "cli/modelspec/agent-bundle.json": render(cli_bundle()).encode(),
        "qa/fixtures/mcp-tools.json": render(capture_tools()).encode(),
    }


def pytest_configure(config):
    # Timing assertions. CI runs them in their own serial step (no xdist), so
    # the bound measures the code, not four workers fighting for the runner.
    config.addinivalue_line("markers", "perf: wall-clock bound; CI runs these serially")
