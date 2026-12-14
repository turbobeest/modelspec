"""Catalogue model indexes, URL helpers, and Hugging Face front-matter helpers."""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import yaml

from .identity import _published_subject, normalise_name
from .models import Claim, REPO_ROOT, _CATALOGUE_ROOT, _FALLBACK_CATALOGUE, _catalogue_root

def _hf_json(text: str) -> Mapping[str, Any] | None:
    try:
        data = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return data if isinstance(data, Mapping) else None


def _hf_architecture_repo(url: str | None) -> tuple[str, str] | None:
    parts = _url_parts(url or "")
    if not parts or parts[0].casefold() != "huggingface.co":
        return None
    path = parts[1:]
    if len(path) in (4, 6) and path[:2] == ["api", "models"]:
        if len(path) == 6 and path[4] != "revision":
            return None
        return path[2], path[3]
    if (
        len(path) == 5
        and path[2] in {"raw", "resolve", "blob"}
        and path[4] in {"config.json", "README.md"}
    ):
        return path[0], path[1]
    return None


def _hf_bound_subject(claim: Claim, text: str, page_url: str | None) -> str | None:
    repo = _hf_architecture_repo(page_url)
    if repo is None:
        return None
    full = "/".join(repo)
    qualified = [name for name in claim.names if "/" in name]
    if qualified:
        # The full repository ID binds the owner as well as the model.
        bound = _published_subject(full, qualified)
    else:
        bound = _published_subject(repo[1], claim.names)
    if bound is None:
        return None
    data = _hf_json(text)
    if data is not None and ("config" in data or "safetensors" in data):
        if not isinstance(data.get("id"), str) or data["id"].casefold() != full.casefold():
            return None
    return _published_subject(repo[1], claim.names) or bound


def _hf_api_repo(url: str | None) -> tuple[str, str] | None:
    """``(owner, repo)`` of a Hub model API URL (``/api/models/<owner>/<repo>``)."""
    parts = _url_parts(url or "")
    if not parts or parts[0].casefold() != "huggingface.co" or len(parts) != 5 \
            or parts[1:3] != ["api", "models"]:
        return None
    return parts[3], parts[4]


def _hf_readme_url(url: str | None) -> bool:
    parts = _url_parts(url or "")
    return bool(parts) and parts[0].casefold() == "huggingface.co" and len(parts) == 6 \
        and parts[3] in {"raw", "resolve", "blob"} and parts[5] == "README.md"


_HF_FILE_VERBS = frozenset({"raw", "resolve", "blob"})
#: SPDX ids for the shared generic texts. ``license: other`` is not one of them.


_ROOT_LICENCE_NAME = re.compile(r"(?i)^(license|licence|copying)")


def _url_parts(url: str) -> list[str] | None:
    """Host and path segments, without a scheme, ``www.``, query or fragment."""
    text = url.strip().strip("\"'")
    if not text:
        return None
    text = re.sub(r"^https?://", "", text, flags=re.I)
    text = re.sub(r"^www\.", "", text, flags=re.I)
    text = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    parts = [part for part in text.split("/") if part]
    return parts or None


def _licence_url_key(url: str) -> str:
    """Scheme, host case, a leading ``www.`` and a trailing ``.txt`` do not differ.

    On huggingface.co, ``/raw/<rev>/<path>``, ``/resolve/<rev>/<path>`` and
    ``/blob/<rev>/<path>`` name the same file.
    """
    text = url.strip().strip("\"'")
    text = re.sub(r"^https?://", "", text, flags=re.I)
    text = re.sub(r"^www\.", "", text, flags=re.I)
    text = text.split("#", 1)[0].split("?", 1)[0].rstrip("/")
    if text.casefold().endswith(".txt"):
        text = text[:-4]
    parts = [part for part in text.split("/") if part]
    if (len(parts) >= 4 and parts[0].casefold() == "huggingface.co"
            and parts[3].casefold() in _HF_FILE_VERBS):
        del parts[3]
    return "/".join(parts).casefold()


def _hf_repo(url: str) -> tuple[str, str, str] | None:
    """``(host, org, repo)`` casefolded, when ``url`` is on huggingface.co."""
    parts = _url_parts(url)
    if parts is None or len(parts) < 3 or parts[0].casefold() != "huggingface.co":
        return None
    return parts[0].casefold(), parts[1].casefold(), parts[2].casefold()


def _hf_repo_name(url: str) -> str | None:
    """The repository segment of a huggingface.co URL, as published."""
    parts = _url_parts(url)
    if parts is None or len(parts) < 3 or parts[0].casefold() != "huggingface.co":
        return None
    return parts[2]


def _hf_file(url: str) -> bool:
    """A root licence file on huggingface.co.

    ``huggingface.co/<org>/<repo>/(raw|resolve|blob)/<rev>/<name>``. ``name``
    is one path segment and starts with ``LICENSE``, ``LICENCE`` or
    ``COPYING``, in any case. ``README.md``, ``config.json`` and a file in a
    subdirectory are not.
    """
    parts = _url_parts(url)
    if parts is None or len(parts) != 6 or parts[0].casefold() != "huggingface.co":
        return False
    if parts[3].casefold() not in _HF_FILE_VERBS:
        return False
    return _ROOT_LICENCE_NAME.match(parts[5]) is not None


def _front_matter(page: str) -> str:
    """YAML front matter when the page opens with fences. Otherwise the page.

    A Hugging Face README keeps ``license:`` and ``license_link:`` between
    the fences. A region that is only those fields has no fences.
    """
    if not page.startswith("---"):
        return page
    parts = page.split("---", 2)
    if len(parts) < 3 or parts[0].strip():
        return page
    return parts[1]


# A normalised page has no fences: ``---`` is only punctuation, so text-default
# drops it. The front matter is then the leading ``key: value`` lines. A colon
# has to be followed by a space, so a URL (``https://``) is not a key.
_KEY_LINE = re.compile(
    r"^[A-Za-z_][\w-]*[ \t]*:(?:[ \t]+(?P<value>\S(?:.*\S)?)|[ \t]*)$"
)
_LIST_ITEM = re.compile(r"^[ \t]*-[ \t]+\S")
_HEADING_LINE = re.compile(r"^[ \t]*#[ \t]*\S")


def _load_mapping(text: str) -> Mapping[str, Any] | None:
    try:
        data = yaml.safe_load(text)
    except yaml.YAMLError:
        return None
    if not isinstance(data, dict):
        return None
    return data


def _fenced_front_matter(page: str) -> str | None:
    """The text between opening fences, or ``None`` when the page has none."""
    if not page.startswith("---"):
        return None
    parts = page.split("---", 2)
    if len(parts) < 3 or parts[0].strip():
        return None
    return parts[1]


def _leading_mapping_block(page: str) -> str:
    """Leading ``key: value`` lines, including ``base_model:`` then ``- id``.

    A heading, a blank line, or any other line ends the block. That is the
    front matter left after the text normaliser drops the fences.
    """
    taken: list[str] = []
    in_list = False
    for line in page.splitlines():
        if not line.strip():
            if taken:
                break
            continue
        if _HEADING_LINE.match(line):
            break
        key = _KEY_LINE.match(line)
        if key:
            taken.append(line)
            in_list = key.group("value") is None
            continue
        if in_list and _LIST_ITEM.match(line):
            taken.append(line)
            continue
        break
    return "\n".join(taken)


def _front_matter_mapping(page: str) -> Mapping[str, Any] | None:
    """The page's YAML mapping, fenced or the normalised leading keys."""
    text = page.lstrip("\ufeff")
    fenced = _fenced_front_matter(text)
    if fenced is not None:
        return _load_mapping(fenced)
    block = _leading_mapping_block(text)
    if not block:
        return None
    return _load_mapping(block)


def _declared_base_models(page: str) -> tuple[str, ...]:
    """Repository ids in the front matter ``base_model`` string or list."""
    data = _front_matter_mapping(page)
    if not data or "base_model" not in data:
        return ()
    raw = data["base_model"]
    if isinstance(raw, str):
        items: tuple[Any, ...] = (raw,)
    elif isinstance(raw, list):
        items = tuple(raw)
    else:
        return ()
    return tuple(item.strip() for item in items if isinstance(item, str) and item.strip())


def _page_declares_base(page: str, base: str) -> bool:
    """The front matter ``base_model`` entry lists this repository id."""
    wanted = base.strip().casefold()
    if not wanted:
        return False
    return any(item.casefold() == wanted for item in _declared_base_models(page))


def _catalogue_model_aliases() -> Mapping[str, frozenset[str]]:
    """Canonical model IDs indexed by names published on their cards."""
    return _catalogue_model_index(_CATALOGUE_ROOT.get())[0]


def _catalogue_display_names() -> Mapping[str, frozenset[str]]:
    """Canonical model IDs indexed by their cards' display names only."""
    return _catalogue_model_index(_CATALOGUE_ROOT.get())[1]


@cache
def _catalogue_model_index(
    root: Path | None = None,
) -> tuple[Mapping[str, frozenset[str]], Mapping[str, frozenset[str]]]:
    aliases: dict[str, set[str]] = {}
    display: dict[str, set[str]] = {}
    for path in ((root or REPO_ROOT) / "models").rglob("*.md"):
        model_id = display_name = None
        with path.open(encoding="utf-8", errors="replace") as card:
            for line in card:
                if line.startswith("model_id:"):
                    model_id = line.split(":", 1)[1].strip().strip("'\"")
                elif line.startswith("display_name:"):
                    display_name = line.split(":", 1)[1].strip().strip("'\"")
                elif line.strip() == "---" and model_id is not None:
                    break
        if not model_id:
            continue
        for alias in (model_id, model_id.rsplit("/", 1)[-1], display_name):
            if alias:
                aliases.setdefault(normalise_name(alias.replace("+", " plus ")), set()).add(model_id)
        if display_name:
            display.setdefault(normalise_name(display_name.replace("+", " plus ")), set()).add(model_id)
    return ({alias: frozenset(ids) for alias, ids in aliases.items()},
            {name: frozenset(ids) for name, ids in display.items()})


def _catalogue_model_matches(published: str) -> frozenset[str]:
    """The cards a published name can mean. When it matches several, a card whose
    display name is exactly that name is the one (MODEL-205: "Claude Haiku 4.5" is
    the dated card so named, not the alias card whose ID stem reads the same)."""
    raw = re.sub(r"(?i)\s+model$", "", published.strip())
    label = normalise_name(raw.replace("+", " plus "))
    matches = _catalogue_model_aliases().get(label, frozenset())
    if len(matches) > 1:
        # A literal ID ("claude-haiku-4-5") is that card; a name is the card so named.
        literal = frozenset(m for m in matches
                            if raw.casefold() in {m.casefold(), m.rsplit("/", 1)[-1].casefold()})
        named = _catalogue_display_names().get(label, frozenset()) & matches
        for narrowed in (literal, named):
            if len(narrowed) == 1:
                return narrowed
    return matches


def _covered_model_matches(published: str) -> frozenset[str]:
    """A ``models_covered`` name's cards: the public match, or, with none and a
    ``fallback_catalogue`` set, the fallback cards' match (MODEL-608)."""
    matches = _catalogue_model_matches(published)
    fallback = _FALLBACK_CATALOGUE.get()
    if not matches and fallback is not None:
        with _catalogue_root(fallback):
            matches = _catalogue_model_matches(published)
    return matches


def _catalogue_model_id(published: str) -> str | None:
    matches = _catalogue_model_matches(published)
    return next(iter(matches)) if len(matches) == 1 else None


@cache
def _catalogue_readme_repositories() -> Mapping[str, str]:
    repositories: dict[str, str] = {}
    for path in (REPO_ROOT / "models").rglob("*.md"):
        model_id = url = None
        in_sources = False
        with path.open(encoding="utf-8", errors="replace") as card:
            if next(card, "").strip() != "---":
                continue
            for line in card:
                if line.strip() == "---":
                    break
                if line.startswith("model_id:"):
                    model_id = line.split(":", 1)[1].strip().strip("'\"")
                if line and not line[0].isspace():
                    in_sources = line.strip() == "sources:"
                if in_sources and (match := re.match(r"\s+huggingface_url:\s*(.+)", line)):
                    url = match.group(1).strip().strip("'\"")
        if not model_id or not url:
            continue
        parsed = urlsplit(url)
        repo = parsed.path.strip("/").split("/")
        if parsed.hostname == "huggingface.co" and len(repo) == 2 and all(repo):
            repositories[model_id] = "/".join(repo)
    return repositories


def _registered_readme_claim(claim: Claim, source_url: str | None) -> Claim:
    """Expose a card's registered repository identity only at that exact README."""
    if not source_url or not urlsplit(source_url).path.endswith("/README.md"):
        return claim
    repo = _hf_architecture_repo(source_url)
    if repo is None:
        return claim
    registered = _catalogue_readme_repositories()
    subjects = {claim.subject} if claim.subject in registered else set()
    if not subjects:
        for name in claim.names:
            identity = normalise_name(name.replace("+", " plus "))
            matches = _catalogue_model_aliases().get(identity, frozenset())
            if len(matches) > 1:
                display = _catalogue_display_names().get(identity, frozenset())
                matches = display if len(display) == 1 else matches
            if len(matches) == 1:
                subjects.update(matches)
        subjects &= registered.keys()
        if len(subjects) != 1:
            return claim
    repository = _published_subject("/".join(repo), tuple(
        registered[subject] for subject in subjects if subject in registered))
    if repository is None:
        return claim
    names = tuple(dict.fromkeys((*claim.names, repository, repo[1])))
    return replace(claim, names=names)
