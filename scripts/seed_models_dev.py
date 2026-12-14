#!/usr/bin/env python3
"""Seed ModelSpec cards from the models.dev API.

Fetches https://models.dev/api.json, maps entries to ModelCard objects,
and writes YAML+Markdown model cards to the models/ directory.

Usage:
    source .venv/bin/activate && python scripts/seed_models_dev.py
"""

from __future__ import annotations

import contextlib
import os
import re
import sys
import tempfile
from datetime import date, datetime, timezone
from pathlib import Path

import httpx
import yaml

# Ensure the project root is on sys.path
PROJECT_ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(PROJECT_ROOT))

from scripts.card_updates import StaleNotice, carry_guide_forward, write_notices  # noqa: E402
from scripts import attribution  # noqa: E402

KNOWN_IDENTITIES_PATH = PROJECT_ROOT / "scripts" / "models_dev_known_identities.yaml"

from schema.card import (
    ModelCard,
    Identity,
    Licensing,
    Modalities,
    TextDetail,
    VisionDetail,
    AudioDetail,
    VideoDetail,
    ImageGenDetail,
    Capabilities,
    ReasoningCapability,
    ToolUseCapability,
    Cost,
    Sources,
    Availability,
    PlatformEntry,
)
from schema.enums import ModelStatus, ModelType, Modality


# ── Provider configuration ──────────────────────────────────────
# Map models.dev provider IDs to our directory slugs and display names.
# These are the pages the seeder reads. A page is where a model is OFFERED:
# Alibaba's page lists Moonshot's Kimi K3 and DeepSeek's V4 Flash. Who built a
# listed model is decided by scripts/attribution.py, never by the page
# (MODEL-82); the page's own organisation is only one candidate.
PROVIDER_MAP: dict[str, dict] = {
    "openai": {
        "slug": "openai",
        "display": "OpenAI",
        "country": "US",
        "org_type": "private",
    },
    "anthropic": {
        "slug": "anthropic",
        "display": "Anthropic",
        "country": "US",
        "org_type": "private",
    },
    "google": {
        "slug": "google",
        "display": "Google DeepMind",
        "country": "US",
        "org_type": "private",
    },
    "llama": {
        "slug": "meta",
        "display": "Meta",
        "country": "US",
        "org_type": "private",
    },
    "mistral": {
        "slug": "mistral",
        "display": "Mistral AI",
        "country": "FR",
        "org_type": "private",
    },
    "deepseek": {
        "slug": "deepseek",
        "display": "DeepSeek",
        "country": "CN",
        "org_type": "private",
    },
    "alibaba": {
        "slug": "qwen",
        "display": "Alibaba / Qwen Team",
        "country": "CN",
        "org_type": "private",
    },
    "xai": {
        "slug": "xai",
        "display": "xAI",
        "country": "US",
        "org_type": "private",
    },
    "cohere": {
        "slug": "cohere",
        "display": "Cohere",
        "country": "CA",
        "org_type": "private",
    },
    "minimax": {
        "slug": "minimax",
        "display": "MiniMax",
        "country": "CN",
        "org_type": "private",
    },
    "perplexity": {
        "slug": "perplexity",
        "display": "Perplexity AI",
        "country": "US",
        "org_type": "private",
    },
    "moonshotai": {
        "slug": "moonshot",
        "display": "Moonshot AI",
        "country": "CN",
        "org_type": "private",
    },
    "inception": {
        "slug": "inception",
        "display": "Inception (Mercury)",
        "country": "AE",
        "org_type": "private",
    },
    "stepfun": {
        "slug": "stepfun",
        "display": "StepFun",
        "country": "CN",
        "org_type": "private",
    },
    "cerebras": {
        "slug": "cerebras",
        "display": "Cerebras",
        "country": "US",
        "org_type": "private",
    },
    # NOTE: perplexity-agent excluded -- it lists proxy entries for other
    # providers' models (openai/*, anthropic/*, etc.), not original Perplexity models.
    # The "perplexity" provider already covers Sonar models.
    "upstage": {
        "slug": "upstage",
        "display": "Upstage",
        "country": "KR",
        "org_type": "private",
    },
}


MODELS_DEV_URL = "https://models.dev/api.json"


class SourceError(RuntimeError):
    """models.dev could not be read, or did not return what the seeder needs.

    Treated as fatal before anything is written. A broken source must never
    look like a quiet day with no new models.
    """


def check_payload(api_data: object) -> None:
    """Refuse a payload that is not the models.dev provider → models shape."""
    if not isinstance(api_data, dict):
        raise SourceError(f"expected a JSON object of providers, got {type(api_data).__name__}")
    present = [pid for pid in PROVIDER_MAP if pid in api_data]
    if not present:
        raise SourceError(
            f"none of the {len(PROVIDER_MAP)} mapped providers are in the payload "
            f"({len(api_data)} top-level keys)"
        )
    for provider_id in present:
        provider_data = api_data[provider_id]
        if not isinstance(provider_data, dict):
            raise SourceError(f"provider '{provider_id}' is not an object")
        raw_models = provider_data.get("models")
        if not isinstance(raw_models, dict):
            raise SourceError(f"provider '{provider_id}' has no 'models' object")
        for model_key, raw_model in raw_models.items():
            if not isinstance(raw_model, dict):
                raise SourceError(f"model '{provider_id}/{model_key}' is not an object")


def fetch_models_dev() -> dict:
    """Fetch and shape-check the models.dev payload, or raise SourceError."""
    try:
        resp = httpx.get(
            MODELS_DEV_URL,
            headers={"User-Agent": "ModelSpec-Seeder/1.0"},
            follow_redirects=True,
            timeout=60,
        )
        resp.raise_for_status()
        api_data = resp.json()
    except httpx.HTTPError as exc:
        raise SourceError(f"{type(exc).__name__}: {exc}") from exc
    except ValueError as exc:  # JSONDecodeError
        raise SourceError(f"response is not valid JSON: {exc}") from exc
    check_payload(api_data)
    return api_data


def write_card_atomically(file_path: Path, content: str) -> None:
    """Write via a sibling temp file and rename, so no reader ever sees half a card."""
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{file_path.name}.", suffix=".tmp", dir=file_path.parent
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, file_path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(tmp_name)
        raise


def slugify(name: str) -> str:
    """Turn a model name/id into a filesystem-safe slug.

    Examples:
        'Claude Opus 4.5' -> 'claude-opus-4-5'
        'gpt-5.2-codex'   -> 'gpt-5-2-codex'
        'GPT-OSS-120B'    -> 'gpt-oss-120b'
    """
    s = name.lower().strip()
    # Replace dots with dashes (version numbers: 4.5 -> 4-5)
    s = s.replace(".", "-")
    # Replace underscores, slashes, colons with dashes
    s = re.sub(r"[_/:\\]+", "-", s)
    # Replace spaces and other non-alphanum-dash with dashes
    s = re.sub(r"[^a-z0-9-]+", "-", s)
    # Collapse multiple dashes
    s = re.sub(r"-+", "-", s)
    # Strip leading/trailing dashes
    s = s.strip("-")
    return s


def load_known_identities(path: Path | None = None) -> dict[str, str]:
    """Load the explicit models.dev → canonical catalogue mapping.

    Keys are models.dev ``provider/id`` strings and, when present, the seeder's
    ``slug/file-slug`` identity. Values are catalogue ``model_id``s. Display
    names never appear here.
    """
    path = path or KNOWN_IDENTITIES_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = raw.get("identities")
    if not isinstance(rows, list):
        raise ValueError(f"{path} has no identities list")
    mapping: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{path} identity row is not a mapping: {row!r}")
        try:
            models_dev_id = row["models_dev"]
            canonical = row["canonical"]
        except KeyError as exc:
            raise ValueError(f"{path} identity row missing {exc}: {row!r}") from exc
        keys = [models_dev_id]
        seeder_id = row.get("seeder")
        if seeder_id:
            keys.append(seeder_id)
        for key in keys:
            previous = mapping.get(key)
            if previous and previous != canonical:
                raise ValueError(
                    f"conflicting identity {key}: {previous} vs {canonical}"
                )
            mapping[key] = canonical
    return mapping


def load_skipped_listings(path: Path | None = None) -> dict[str, str]:
    """Load exact models.dev IDs that are not models, with their review reasons."""
    path = path or KNOWN_IDENTITIES_PATH
    raw = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
    rows = raw.get("skips", [])
    if not isinstance(rows, list):
        raise ValueError(f"{path} skips must be a list")
    skipped: dict[str, str] = {}
    for row in rows:
        if not isinstance(row, dict):
            raise ValueError(f"{path} skip row is not a mapping: {row!r}")
        models_dev_id = row.get("models_dev")
        reason = row.get("reason")
        if not isinstance(models_dev_id, str) or not models_dev_id.strip():
            raise ValueError(f"{path} skip row needs a models_dev id: {row!r}")
        if not isinstance(reason, str) or not reason.strip():
            raise ValueError(f"{path} skip row needs a reason: {row!r}")
        if models_dev_id in skipped and skipped[models_dev_id] != reason:
            raise ValueError(f"{path} conflicting skip reasons for {models_dev_id}")
        skipped[models_dev_id] = reason
    return skipped


def models_dev_identity(provider_id: str, raw: dict, model_key: str) -> str:
    """The models.dev identity: ``<provider>/<id>`` as published."""
    return f"{provider_id}/{raw.get('id', model_key)}"


def seeder_model_id(provider_cfg: dict, raw: dict, model_key: str) -> str:
    """The identity the seeder would mint: ``<provider-slug>/<file-slug>``."""
    return f"{provider_cfg['slug']}/{slugify(raw.get('id', model_key))}"


def seeder_file_path(
    models_dir: Path, provider_cfg: dict, raw: dict, model_key: str
) -> Path:
    return models_dir / provider_cfg["slug"] / f"{slugify(raw.get('id', model_key))}.md"


def canonical_card_path(models_dir: Path, canonical_id: str) -> Path:
    provider, sep, slug = canonical_id.partition("/")
    if not sep or not provider or not slug:
        raise ValueError(f"canonical id must be provider/slug, got {canonical_id!r}")
    return models_dir / provider / f"{slug}.md"


def already_held(
    *,
    models_dev_id: str,
    seeder_id: str,
    file_path: Path,
    models_dir: Path,
    known: dict[str, str],
    new_only: bool,
    skipped: dict[str, str] | None = None,
) -> str | None:
    """Return a skip reason if this models.dev row must not become a new card.

    ``known:<canonical>`` — explicit registry, and that card file exists.
    ``exists`` — ``--new-only`` and the seeder path is already a card.
    ``not-model:<reason>`` — an exact models.dev ID explicitly excluded by review.

    Display names are not an argument and are never consulted. A registry row
    whose canonical card is missing is ignored, so a typo cannot swallow a
    genuinely new model.
    """
    if skipped and models_dev_id in skipped:
        return f"not-model:{skipped[models_dev_id]}"
    for key in (models_dev_id, seeder_id):
        canonical = known.get(key)
        if canonical and canonical_card_path(models_dir, canonical).is_file():
            return f"known:{canonical}"
    if new_only and file_path.exists():
        return "exists"
    return None


_HF_REPO_URL = re.compile(r"huggingface\.co/([^/\s\"']+/[^/\s\"'#?]+)", re.I)


class CatalogueIdentity:
    """One existing card, reduced to the fields a duplicate warning compares."""

    def __init__(
        self,
        model_id: str,
        display_name: str,
        release_date: str,
        hf_repos: frozenset[str],
    ) -> None:
        self.model_id = model_id
        self.display_name = display_name
        self.release_date = release_date
        self.hf_repos = hf_repos


def normalize_display_name(name: str) -> str:
    """Case-fold and collapse whitespace. Punctuation stays, so 5.3 is not 5 3."""
    return " ".join(name.casefold().split())


def release_day(value: object) -> str:
    if value is None:
        return ""
    if hasattr(value, "isoformat"):
        return str(value.isoformat())[:10]
    return str(value).strip()[:10]


def huggingface_repo(value: str) -> str | None:
    """``org/name`` from a Hub URL or a bare id. Homepage URLs carry no repo."""
    if not value:
        return None
    match = _HF_REPO_URL.search(value)
    if match:
        return match.group(1).casefold().removesuffix(".git")
    text = value.strip()
    if text.lower().startswith("hf:"):
        text = text[3:]
    if text.startswith("http") or " " in text:
        return None
    parts = [part for part in text.split("/") if part]
    if len(parts) < 2:
        return None
    return f"{parts[-2]}/{parts[-1]}".casefold().removesuffix(".git")


def repos_in(value: object) -> set[str]:
    found: set[str] = set()
    if isinstance(value, str):
        repo = huggingface_repo(value)
        if repo:
            found.add(repo)
    elif isinstance(value, dict):
        for item in value.values():
            found.update(repos_in(item))
    elif isinstance(value, list):
        for item in value:
            found.update(repos_in(item))
    return found


def _front_matter(text: str) -> dict:
    if text.startswith("---"):
        parts = text.split("---", 2)
        if len(parts) >= 3:
            loaded = yaml.safe_load(parts[1]) or {}
            return loaded if isinstance(loaded, dict) else {}
    loaded = yaml.safe_load(text) or {}
    return loaded if isinstance(loaded, dict) else {}


def card_hf_repos(data: dict) -> set[str]:
    sources = data.get("sources") if isinstance(data.get("sources"), dict) else {}
    availability = data.get("availability") if isinstance(data.get("availability"), dict) else {}
    hugging = availability.get("huggingface") if isinstance(availability.get("huggingface"), dict) else {}
    found: set[str] = set()
    for value in (
        sources.get("huggingface_url"),
        hugging.get("model_id"),
        hugging.get("url"),
    ):
        if isinstance(value, str):
            repo = huggingface_repo(value)
            if repo:
                found.add(repo)
    return found


def load_catalogue_identities(models_dir: Path) -> list[CatalogueIdentity]:
    """Display name, release day, and Hugging Face repos of every card on disk."""
    if not models_dir.is_dir():
        return []
    identities: list[CatalogueIdentity] = []
    for path in sorted(models_dir.glob("*/*.md")):
        data = _front_matter(path.read_text(encoding="utf-8"))
        model_id = str(data.get("model_id") or "").strip()
        if not model_id:
            continue
        identities.append(
            CatalogueIdentity(
                model_id=model_id,
                display_name=normalize_display_name(str(data.get("display_name") or "")),
                release_date=release_day(data.get("release_date")),
                hf_repos=frozenset(card_hf_repos(data)),
            )
        )
    return identities


class LabIndex:
    """Card slugs and display names per lab directory (MODEL-604).

    Read from disk once, then extended with every card the run proposes, so a
    dry run and a write run hold the same cards at each step.
    """

    def __init__(self) -> None:
        self.slugs: dict[str, set[str]] = {}
        self.names: dict[str, dict[str, set[str]]] = {}
        self._name_of: dict[tuple[str, str], str] = {}

    @classmethod
    def from_disk(cls, models_dir: Path) -> "LabIndex":
        index = cls()
        if not models_dir.is_dir():
            return index
        for path in sorted(models_dir.glob("*/*.md")):
            data = _front_matter(path.read_text(encoding="utf-8"))
            index.add(path.parent.name, path.stem, str(data.get("display_name") or ""))
        return index

    def add(self, lab: str, slug: str, display_name: str) -> None:
        """Record a card; a rewritten card's old display name is forgotten."""
        self.slugs.setdefault(lab, set()).add(slug)
        old = self._name_of.pop((lab, slug), None)
        if old:
            self.names[lab][old].discard(slug)
        name = normalize_display_name(display_name)
        if name:
            self.names.setdefault(lab, {}).setdefault(name, set()).add(slug)
            self._name_of[(lab, slug)] = name


def held_by_lab(
    *,
    lab: str,
    file_slug: str,
    display_name: str,
    index: LabIndex,
    strip_only: bool = False,
) -> str | None:
    """The other card in ``lab`` this listing already is, or None (MODEL-604).

    Two matches, both exact and both inside one lab:

    - the slug and a card slug there differ only by one leading ``<lab>-``
      (``zhipu-glm-5-3`` is ``zhipu/glm-5-3``, and the other way round). Only
      the lab prefix is removed and only an exact slug matches, so
      ``zhipu-glm-5-3-air`` never maps to ``glm-5-3``;
    - the normalised display name equals a card's there.

    ``strip_only`` (used before the creator is settled) keeps only the first
    direction, where the listing's own id carries ``<lab>-``, and no names.

    The listing's own path never counts: rewriting a card is not a duplicate.
    """
    slugs = index.slugs.get(lab, set())
    head = f"{lab}-"
    twins = []
    if file_slug.startswith(head) and len(file_slug) > len(head):
        twins.append(file_slug[len(head):])
    if not strip_only:
        twins.append(head + file_slug)
    for twin in twins:
        if twin != file_slug and twin in slugs:
            return f"{lab}/{twin}"
    name = normalize_display_name(display_name)
    if not strip_only and name:
        others = sorted(index.names.get(lab, {}).get(name, set()) - {file_slug})
        if others:
            return f"{lab}/{others[0]}"
    return None


def catalogue_duplicate_warning(
    *,
    display_name: str,
    release_date: object,
    listing: dict,
    identities: list[CatalogueIdentity],
    proposed_model_id: str,
) -> str | None:
    """Warn, and still propose. A name match is not an identity.

    A display name on its own never matches: the registry header keeps those
    proposals unqualified, because dropping a real new model is worse than a
    duplicate a person can reject. The warning fires only when the release
    day matches too, or the Hugging Face repo is one a card already cites.
    """
    name = normalize_display_name(display_name)
    day = release_day(release_date)
    repos = repos_in(listing)
    hits: list[tuple[str, list[str]]] = []
    for ident in identities:
        if ident.model_id == proposed_model_id:
            continue
        reasons: list[str] = []
        if name and day and ident.display_name == name and ident.release_date == day:
            reasons.append("same normalized display name and release date")
        overlap = repos & set(ident.hf_repos)
        if overlap:
            reasons.append(f"same Hugging Face repo {sorted(overlap)[0]}")
        if reasons:
            hits.append((ident.model_id, reasons))
    if not hits:
        return None
    hits.sort(key=lambda item: item[0])
    return "; ".join(
        f"POSSIBLE DUPLICATE of {model_id}: {'; '.join(reasons)}"
        for model_id, reasons in hits
    )


def mark_possible_duplicate(line: str, warning: str | None) -> str:
    """Put the warning on a ``    NEW`` line.

    Daily research copies those lines into the job summary
    (``grep '^    NEW' survey.txt``). A following line never gets there.
    """
    if not warning:
        return line
    return f"{line}  {warning}"


def render_duplicate_report(findings: list[tuple[str, str]]) -> str:
    """Section for ``--attribution-report``.

    The write step passes that path, and the workflow pastes the file into
    the pull request body. The dry-run survey does not, which is why
    ``mark_possible_duplicate`` also stamps the ``    NEW`` line.
    """
    if not findings:
        return ""
    lines = [
        "### Possible duplicates",
        "",
        "These listings were still proposed. A matching name or repo is not "
        "an identity; the registry is. Drop a card when it is the model named here.",
        "",
    ]
    for proposed, warning in findings:
        lines.append(f"- `{proposed}`: {warning}")
    lines.append("")
    return "\n".join(lines)


def map_modalities(raw: dict) -> tuple[list[Modality], list[Modality]]:
    """Map models.dev modality strings to Modality enum values."""
    modality_map = {
        "text": Modality.TEXT,
        "image": Modality.IMAGE,
        "audio": Modality.AUDIO,
        "video": Modality.VIDEO,
        "pdf": Modality.PDF,
        "code": Modality.CODE,
        "embeddings": Modality.EMBEDDINGS,
    }
    inputs = []
    for m in raw.get("input", []):
        if m in modality_map:
            inputs.append(modality_map[m])
    outputs = []
    for m in raw.get("output", []):
        if m in modality_map:
            outputs.append(modality_map[m])
    return inputs, outputs


def determine_model_type(
    name: str,
    raw: dict,
    input_modalities: list[Modality],
    output_modalities: list[Modality],
) -> ModelType:
    """Determine the primary model type from name, flags, and modalities."""
    name_lower = name.lower()

    # Embedding models
    if "embed" in name_lower:
        return ModelType.EMBEDDING_TEXT

    # Reranker
    if "rerank" in name_lower:
        return ModelType.RERANKER

    # ASR / whisper
    if "whisper" in name_lower or "asr" in name_lower:
        return ModelType.AUDIO_ASR

    # TTS
    if "tts" in name_lower:
        return ModelType.AUDIO_TTS

    # Image generation
    if Modality.IMAGE in output_modalities:
        return ModelType.IMAGE_GENERATION
    if "flux" in name_lower or "dall" in name_lower or "imagen" in name_lower:
        return ModelType.IMAGE_GENERATION

    # Video generation
    if Modality.VIDEO in output_modalities:
        return ModelType.VIDEO_GENERATION

    # Coding models
    if "coder" in name_lower or "codex" in name_lower or "codestral" in name_lower or "devstral" in name_lower:
        return ModelType.LLM_CODE

    # Reasoning models
    if raw.get("reasoning", False):
        return ModelType.LLM_REASONING

    # Vision-language models
    if Modality.IMAGE in input_modalities or "vision" in name_lower or "-vl" in name_lower:
        return ModelType.VLM

    # Audio realtime
    if "realtime" in name_lower and (Modality.AUDIO in input_modalities or Modality.AUDIO in output_modalities):
        return ModelType.AUDIO_REALTIME

    # Default
    return ModelType.LLM_CHAT


def map_status(raw: dict) -> ModelStatus:
    """Map models.dev status hints to ModelStatus."""
    name_lower = raw.get("name", "").lower()
    raw_id = raw.get("id", "").lower()

    if "preview" in name_lower or "preview" in raw_id:
        return ModelStatus.PREVIEW
    if "beta" in name_lower or "beta" in raw_id:
        return ModelStatus.BETA
    if "alpha" in name_lower or "alpha" in raw_id:
        return ModelStatus.ALPHA
    if "deprecated" in name_lower:
        return ModelStatus.DEPRECATED
    if "exp" in name_lower or "-exp" in raw_id:
        return ModelStatus.PREVIEW

    return ModelStatus.ACTIVE


def org_cfg(org: attribution.Org) -> dict:
    """A registry organisation in the shape build_model_card takes."""
    return {"slug": org.slug, "display": org.display, "country": org.country}


def listing_availability(provider_id: str, raw: dict, model_key: str) -> Availability:
    """The listing page as availability: it offers the model, it did not make it."""
    config = attribution.load_config()
    entry = PlatformEntry(
        available=True,
        model_id=str(raw.get("id", model_key)),
        url=f"https://models.dev/{provider_id}",
        notes=f"Listed on models.dev provider '{attribution.safe(provider_id, 60)}'. "
        "Availability, not authorship (MODEL-82).",
    )
    availability = Availability()
    field_name = config.availability_fields.get(provider_id)
    if field_name and isinstance(getattr(availability, field_name, None), PlatformEntry):
        entry.url = getattr(availability, field_name).url or entry.url
        setattr(availability, field_name, entry)
    else:
        availability.other_platforms = [entry]
    return availability


def utc_today() -> date:
    """Return today's calendar date in UTC (MODEL-666)."""
    return datetime.now(timezone.utc).date()


def build_model_card(
    raw: dict,
    provider_id: str,
    provider_cfg: dict,
    *,
    listed_by_other: bool = False,
) -> ModelCard:
    """Build a ModelCard from a models.dev model entry.

    ``provider_cfg`` is the CREATOR's organisation. ``listed_by_other`` says the
    page ``provider_id`` is a different organisation offering the model; that
    listing is recorded as availability.
    """
    slug = provider_cfg["slug"]
    display_name = raw.get("name", raw.get("id", "Unknown"))

    # Build the model_id slug
    model_slug = slugify(raw.get("id", display_name))
    model_id = f"{slug}/{model_slug}"

    # Modalities
    raw_modalities = raw.get("modalities", {})
    input_mods, output_mods = map_modalities(raw_modalities)

    # Model type
    model_type = determine_model_type(display_name, raw, input_mods, output_mods)

    # Status
    status = map_status(raw)

    # Limits
    limits = raw.get("limit", {})
    context_window = limits.get("context")
    max_input = limits.get("input")
    max_output = limits.get("output")

    # Cost
    raw_cost = raw.get("cost", {})
    card_date = utc_today().isoformat()

    # Build the card
    card = ModelCard(
        identity=Identity(
            model_id=model_id,
            display_name=display_name,
            provider=slug,
            provider_display=provider_cfg["display"],
            family=raw.get("family", ""),
            version=raw.get("id", ""),
            release_date=raw.get("release_date", ""),
            last_updated=raw.get("last_updated", ""),
            status=status,
            model_type=model_type,
        ),
        licensing=Licensing(
            open_weights=raw.get("open_weights", False),
            origin_country=provider_cfg.get("country", ""),
        ),
        modalities=Modalities(
            input=input_mods,
            output=output_mods,
            text=TextDetail(
                context_window=context_window,
                max_input_tokens=max_input,
                max_output_tokens=max_output,
                json_mode=raw.get("structured_output", None),
            ),
            vision=VisionDetail(
                supported=Modality.IMAGE in input_mods,
            ),
            audio=AudioDetail(
                input_supported=Modality.AUDIO in input_mods,
                output_supported=Modality.AUDIO in output_mods,
            ),
            video=VideoDetail(
                input_supported=Modality.VIDEO in input_mods,
                output_supported=Modality.VIDEO in output_mods,
            ),
            image_generation=ImageGenDetail(
                supported=Modality.IMAGE in output_mods,
            ),
        ),
        capabilities=Capabilities(
            reasoning=ReasoningCapability(
                chain_of_thought=raw.get("reasoning", False),
            ),
            tool_use=ToolUseCapability(
                function_calling=raw.get("tool_call", False),
            ),
        ),
        cost=Cost(
            input=raw_cost.get("input") if raw_cost else None,
            output=raw_cost.get("output") if raw_cost else None,
            cache_read=raw_cost.get("cache_read") if raw_cost else None,
            cache_write=raw_cost.get("cache_write") if raw_cost else None,
        ),
        availability=(
            listing_availability(provider_id, raw, raw.get("id", display_name))
            if listed_by_other
            else Availability()
        ),
        sources=Sources(
            models_dev_url=f"https://models.dev/{provider_id}",
        ),
        card_schema_version="3.0",
        card_author="models.dev-seeder",
        card_created=card_date,
        card_updated=card_date,
        prose_body=_build_prose(display_name, raw, model_type, provider_cfg),
    )

    return card


def _build_prose(
    display_name: str,
    raw: dict,
    model_type: ModelType,
    provider_cfg: dict,
) -> str:
    """Generate a brief prose body for the model card."""
    provider = provider_cfg["display"]
    family = raw.get("family", "")
    lines = [f"# {display_name}", ""]

    # Overview
    type_label = model_type.value.replace("-", " ").title()
    parts = [f"{display_name} is a {type_label} model from {provider}."]
    if family:
        parts.append(f"Part of the {family} family.")
    if raw.get("knowledge"):
        parts.append(f"Knowledge cutoff: {raw['knowledge']}.")
    lines.append(" ".join(parts))
    lines.append("")

    # Quick facts
    facts = []
    if raw.get("reasoning"):
        facts.append("Extended reasoning / chain-of-thought")
    if raw.get("tool_call"):
        facts.append("Function calling / tool use")
    if raw.get("structured_output"):
        facts.append("Structured output (JSON mode)")
    if raw.get("open_weights"):
        facts.append("Open weights")
    if raw.get("attachment"):
        facts.append("File/image attachments")

    if facts:
        lines.append("## Key Features")
        for f in facts:
            lines.append(f"- {f}")
        lines.append("")

    return "\n".join(lines)


def make_judge(config: attribution.Config) -> attribution.Judge | None:
    """The TypeSafe judge, or None when no key is configured (fail closed)."""
    return attribution.TypeSafeJudge.from_env(config)


def make_escalator(config: attribution.Config) -> attribution.Judge | None:
    """The escalation model for Jev's abstentions, or None (MODEL-102).

    Returns None unless the flag is on *and* a key is present; ``Attributor``
    ignores it anyway when the flag is off. Both gates, deliberately: a key
    appearing in the environment must not by itself start spending money at a
    second supplier.
    """
    if not config.escalation.enabled:
        return None
    return attribution.LLMJudge.from_env(config.escalation)


def main() -> None:
    import argparse

    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--new-only", action="store_true",
        help="Only write cards that do not exist yet. Required for any scheduled run: "
             "without it this script overwrites every card, discarding curation.")
    parser.add_argument(
        "--dry-run", action="store_true",
        help="Report what would be written without writing anything.")
    parser.add_argument(
        "--stale-notices", type=Path, default=None,
        help="Write a PR-body snippet here when an overwrite marks an authoring "
             "guide stale because the card's version changed (MODEL-65).")
    parser.add_argument(
        "--attribution-report", type=Path, default=None,
        help="Write a PR-body snippet listing cards whose creator needs review and "
             "listings left uncarded because their creator was not established (MODEL-82).")
    args = parser.parse_args()

    print("Fetching models.dev API...")
    try:
        api_data = fetch_models_dev()
    except SourceError as exc:
        # Fail before writing anything, and never exit 0: a zero here would
        # read as "no new models today".
        print(f"ERROR: models.dev source is broken; no cards written: {exc}", file=sys.stderr)
        sys.exit(2)
    print(f"  Fetched {len(api_data)} providers from API")

    models_dir = PROJECT_ROOT / "models"
    known = load_known_identities()
    skipped = load_skipped_listings()
    total_created = 0
    total_skipped_existing = 0
    total_skipped_known = 0
    total_skipped_non_models = 0
    total_skipped_creator_page = 0
    total_skipped_lab = 0
    total_errors = 0
    created_ids: list[str] = []
    total_completeness = 0.0
    seen_model_ids: set[str] = set()
    stale_notices: list[StaleNotice] = []
    identities = load_catalogue_identities(models_dir)
    lab_index = LabIndex.from_disk(models_dir)
    duplicate_findings: list[tuple[str, str]] = []

    def note_proposal(raw: dict, proposed_id: str) -> str | None:
        warning = catalogue_duplicate_warning(
            display_name=str(raw.get("name") or ""),
            release_date=raw.get("release_date"),
            listing=raw,
            identities=identities,
            proposed_model_id=proposed_id,
        )
        if warning:
            duplicate_findings.append((proposed_id, warning))
        identities.append(
            CatalogueIdentity(
                model_id=proposed_id,
                display_name=normalize_display_name(str(raw.get("name") or "")),
                release_date=release_day(raw.get("release_date")),
                hf_repos=frozenset(repos_in(raw)),
            )
        )
        return warning

    # MODEL-82: who built each listed model. A dry run settles only what code
    # can settle and never calls out; ambiguous listings print as pending.
    attr_config = attribution.load_config()
    registry = attribution.load_registry(models_dir, PROVIDER_MAP)
    page_orgs = {pid: cfg["slug"] for pid, cfg in PROVIDER_MAP.items()}
    judge = None if args.dry_run else make_judge(attr_config)
    ledger_path = PROJECT_ROOT / "scripts" / attribution.LEDGER_PATH.name
    ledger = attribution.Ledger(None if args.dry_run else ledger_path)
    escalator = None if args.dry_run else make_escalator(attr_config)
    attributor = attribution.Attributor(
        api_data, registry, page_orgs, judge, attr_config, ledger, escalator=escalator
    )
    if judge is None and not args.dry_run:
        print("  NOTE: TYPESAFE_API_KEY is not set. Listings whose creator the evidence "
              "does not settle by itself will not be carded.")

    for provider_id, provider_cfg in PROVIDER_MAP.items():
        if provider_id not in api_data:
            print(f"  SKIP: provider '{provider_id}' not found in API")
            continue

        provider_data = api_data[provider_id]
        raw_models = provider_data.get("models", {})

        print(f"\n  Processing {provider_cfg['display']} ({provider_id}): {len(raw_models)} models")

        for model_key, raw_model in raw_models.items():
            try:
                md_id = models_dev_identity(provider_id, raw_model, model_key)
                file_slug = slugify(raw_model.get("id", model_key))
                evidence = attributor.evidence(provider_id, raw_model, model_key)

                # Held already? Look under every organisation the evidence
                # names, not only the page's: qwen/kimi-k3 and moonshot/kimi-k3
                # are the same model. Display names are not consulted here;
                # held_by_lab below compares them inside one lab (MODEL-604).
                orgs_to_check = [provider_cfg["slug"]] + [
                    o for o in evidence.candidates if o != provider_cfg["slug"]
                ]
                held = None
                for org in orgs_to_check:
                    held = already_held(
                        models_dev_id=md_id,
                        seeder_id=f"{org}/{file_slug}",
                        file_path=models_dir / org / f"{file_slug}.md",
                        models_dir=models_dir,
                        known=known,
                        new_only=args.new_only,
                        skipped=skipped,
                    )
                    if held:
                        break
                if held and held.startswith("known:"):
                    canonical = held.split(":", 1)[1]
                    total_skipped_known += 1
                    print(f"    SKIP {md_id} (already {canonical})")
                    continue
                if held and held.startswith("not-model:"):
                    reason = held.split(":", 1)[1]
                    total_skipped_non_models += 1
                    print(f"    SKIP {md_id} (not a model: {reason})")
                    continue
                if held == "exists":
                    total_skipped_existing += 1
                    continue
                # MODEL-604: an id that itself starts with "<lab>-"
                # (zhipu-glm-5-3) is the card that lab holds. Everything else
                # waits for the resolved creator: a name shared with another
                # lab is not an identity. The name is the one the card would get.
                listing_name = str(
                    raw_model.get("name", raw_model.get("id", "Unknown")) or ""
                )
                lab_held = None
                for org in orgs_to_check:
                    lab_held = held_by_lab(
                        lab=org, file_slug=file_slug,
                        display_name=listing_name, index=lab_index, strip_only=True,
                    )
                    if lab_held:
                        break
                if lab_held:
                    total_skipped_lab += 1
                    print(f"    SKIP {attribution.safe(md_id)} (already {lab_held})")
                    continue

                result = attributor.decide(evidence, deterministic_only=args.dry_run)
                attributor.results.append(result)
                if not result.writes_creator:
                    warning = note_proposal(raw_model, md_id)
                    if args.dry_run and result.status == attribution.UNAVAILABLE:
                        print(mark_possible_duplicate(
                            f"    NEW ? {attribution.safe(md_id)} (creator to be judged: "
                            f"{', '.join(result.candidates)})",
                            warning,
                        ))
                        total_created += 1
                    else:
                        print(mark_possible_duplicate(
                            f"    QUEUE {attribution.safe(md_id)}: {result.basis}",
                            warning,
                        ))
                    continue

                creator = result.creator
                lab_held = held_by_lab(
                    lab=creator, file_slug=file_slug,
                    display_name=listing_name, index=lab_index,
                )
                if lab_held:
                    total_skipped_lab += 1
                    print(f"    SKIP {attribution.safe(md_id)} (already {lab_held})")
                    continue
                listed_by_other = creator != provider_cfg["slug"]
                if listed_by_other:
                    # The creator's own page lists it too: card it from there.
                    if creator in evidence.first_party_orgs:
                        total_skipped_creator_page += 1
                        print(f"    SKIP {attribution.safe(md_id)} "
                              f"(by {creator}; carded from its own page)")
                        continue
                    # Never overwrite another organisation's card from a
                    # listing on somebody else's page.
                    if (models_dir / creator / f"{file_slug}.md").exists():
                        total_skipped_existing += 1
                        continue

                card = build_model_card(
                    raw_model,
                    provider_id,
                    org_cfg(registry[creator]),
                    listed_by_other=listed_by_other,
                )

                # Skip duplicates (e.g. perplexity and perplexity-agent overlap)
                if card.identity.model_id in seen_model_ids:
                    continue
                seen_model_ids.add(card.identity.model_id)
                file_path = models_dir / creator / f"{file_slug}.md"
                warning = note_proposal(raw_model, card.identity.model_id)

                if args.dry_run:
                    print(mark_possible_duplicate(f"    NEW {card.identity.model_id}", warning))
                    lab_index.add(creator, file_slug, card.identity.display_name)
                    created_ids.append(card.identity.model_id)
                    total_created += 1
                    continue

                # Validate by round-tripping BEFORE touching disk, then write
                # atomically: a card that does not parse, or a write that dies
                # halfway, must leave no file behind.
                # Overwriting an existing card (never under --new-only): keep its
                # authoring guide, and mark it stale if the version moved.
                notice = None
                if file_path.exists():
                    existing = ModelCard.from_yaml_file(file_path)
                    notice = carry_guide_forward(existing, card)
                content = card.to_yaml()
                loaded = ModelCard.from_yaml_string(content)
                file_path.parent.mkdir(parents=True, exist_ok=True)
                write_card_atomically(file_path, content)
                lab_index.add(creator, file_slug, card.identity.display_name)
                created_ids.append(card.identity.model_id)
                completeness = loaded.card_completeness
                total_completeness += completeness
                total_created += 1
                if notice is not None:
                    stale_notices.append(notice)
                    print(f"    STALE guide {notice.model_id}: {notice.old_version} -> {notice.new_version}")

                flag = ""
                if result.status == attribution.REVIEW:
                    flag = "  REVIEW creator"
                elif result.status == attribution.ESCALATED:
                    flag = "  REVIEW creator (escalated)"
                print(mark_possible_duplicate(
                    f"    OK  {card.identity.model_id:55s} ({completeness:5.1f}% complete){flag}",
                    warning,
                ))

            except Exception as e:
                total_errors += 1
                print(f"    ERR {model_key}: {e}")

    if args.attribution_report is not None and not args.dry_run:
        report = attribution.render_report(
            attributor.results,
            judge_available=judge is not None,
            spent_tokens=attributor.budget.spent,
            escalations=attributor.escalations.spent,
        )
        duplicate_report = render_duplicate_report(duplicate_findings)
        if report and duplicate_report:
            report = report + "\n" + duplicate_report
        elif duplicate_report:
            report = duplicate_report
        if report:
            args.attribution_report.write_text(report, encoding="utf-8")

    if args.stale_notices is not None and not args.dry_run:
        write_notices(stale_notices, args.stale_notices)

    # Summary
    print("\n" + "=" * 70)
    print(f"SUMMARY")
    print(f"  Total cards created:     {total_created}")
    print(f"  Skipped, file exists:    {total_skipped_existing}")
    print(f"  Skipped, known identity: {total_skipped_known}")
    print(f"  Skipped, not a model:    {total_skipped_non_models}")
    print(f"  Skipped, creator's page: {total_skipped_creator_page}")
    print(f"  Skipped, held by lab:    {total_skipped_lab}")
    queued = [r for r in attributor.results if not r.writes_creator]
    print(f"  Creator not established: {len(queued)}")
    print(f"  Possible duplicates:     {len(duplicate_findings)}")
    print(f"  Judgment input tokens:   {attributor.budget.spent}")
    print(f"  Total errors:            {total_errors}")
    if total_created > 0:
        avg = total_completeness / total_created
        print(f"  Average completeness:    {avg:.1f}%")
    print(f"  Unique model IDs:        {len(seen_model_ids)}")
    print(f"  Output directory:        {models_dir}")
    print("=" * 70)
    if total_errors:
        print(f"ERROR: {total_errors} models.dev rows could not be carded", file=sys.stderr)
        sys.exit(1)


if __name__ == "__main__":
    main()


def _summary(created_ids: list[str], skipped: int, errors: int) -> str:
    """A run summary a workflow can paste into a pull request."""
    lines = [f"{len(created_ids)} new cards, {skipped} existing left untouched, {errors} errors"]
    for model_id in sorted(created_ids)[:50]:
        lines.append(f"- {model_id}")
    if len(created_ids) > 50:
        lines.append(f"- ...and {len(created_ids) - 50} more")
    return "\n".join(lines)
