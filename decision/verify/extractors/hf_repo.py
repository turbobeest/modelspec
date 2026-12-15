"""Hugging Face config context and repository metadata extractors."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from dataclasses import field
from typing import Any

from decision.model import DETERMINISTIC, VerificationActor
from ..catalogue import _hf_api_repo, _hf_bound_subject, _hf_json, _hf_readme_url, _url_parts
from .hf_architecture import _config_maps, _hf_config, _nontext_tower_key
from .hf_readme import HFReadmeSpecExtractor, hf_readme_context_cells
from ..identity import _published_subject
from ..models import Claim, Reading, VERIFY_AGENT

# --- Hugging Face structured readers (MODEL-558, Jamie 2026-11-25) -------------------------------
#
# Three deterministic readers for facts a Hub repository states in structured form: the context
# window in ``config.json`` and in README spec tables, the modalities in the repository's declared
# task (``pipeline_tag``), and weights openness in its file list. Each reads only when the page is
# not in doubt and abstains otherwise: an abstention is no reading, never a mismatch.

#: Architecture names whose ``max_position_embeddings`` is a generative model's window.
_HF_GENERATIVE_ARCHITECTURE = re.compile(r"(?:ForCausalLM|ForConditionalGeneration)$")


def _rope_window(scaling: Any, window: int) -> bool:
    """Whether a RoPE scaling block leaves ``window`` the stated whole window (MODEL-558).

    No scaling does. A YaRN scaling does when ``original_max_position_embeddings`` times
    ``factor`` is the window. A ``rope_type`` and a ``type`` that name different kinds, any
    other kind, or a malformed block do not."""
    if scaling is None:
        return True
    if not isinstance(scaling, Mapping):
        return False
    kinds = {scaling[key] for key in ("rope_type", "type") if key in scaling}
    original = scaling.get("original_max_position_embeddings")
    factor = scaling.get("factor")
    return kinds == {"yarn"} and not isinstance(original, bool) and isinstance(original, int) \
        and not isinstance(factor, bool) and isinstance(factor, (int, float)) \
        and original * factor == window


#: Config fields that also state a window. One that differs from ``max_position_embeddings``
#: makes the window unclear.
_HF_OTHER_WINDOW_KEYS = ("n_positions", "n_ctx", "max_sequence_length", "seq_length",
                         "max_seq_len", "model_max_length", "max_position_embeddings")


def hf_config_context_window(config: Mapping[str, Any]) -> int | None:
    """The text model's ``max_position_embeddings``, when it is the model's whole window.

    Read only for a generative architecture (``*ForCausalLM`` or ``*ForConditionalGeneration``;
    an encoder's or embedder's positional range is not its documented input limit), and only
    from the top-level text model: the config itself, or its one ``text_config``. It abstains
    when any other nested map that is not a vision, audio or other non-text tower states a
    window (an encoder or decoder subconfig), when both levels state one, when the text map's
    RoPE scaling is not ``_rope_window``, and when the parent carries a RoPE scaling over a
    ``text_config`` window. Any doubt is no reading.
    """
    architectures = config.get("architectures")
    if not isinstance(architectures, list) or not architectures or not all(
        isinstance(name, str) and _HF_GENERATIVE_ARCHITECTURE.search(name) for name in architectures
    ):
        return None
    text = config.get("text_config")
    if text is not None and not isinstance(text, Mapping):
        return None
    top_has = "max_position_embeddings" in config
    text_has = isinstance(text, Mapping) and "max_position_embeddings" in text
    if top_has == text_has:
        return None  # none stated, or two levels that could disagree
    holder = config if top_has else text
    # Every other map with a window (an encoder or decoder subconfig) makes the limit unclear.
    for key, value in config.items():
        if key == "text_config" or _nontext_tower_key(key) \
                or not isinstance(value, (Mapping, list)):
            continue
        if any("max_position_embeddings" in part for part in _config_maps(value)):
            return None
    if text_has:
        for part in _config_maps(text):
            if part is not text and "max_position_embeddings" in part:
                return None
    window = holder["max_position_embeddings"]
    if isinstance(window, bool) or not isinstance(window, int) or window <= 0:
        return None
    # Another window field anywhere in the text model (the config, its ``text_config`` and every
    # text map below them, at any depth) that states a different number is a conflict.
    for part in _config_maps(config, text_only=True):
        for key in _HF_OTHER_WINDOW_KEYS:
            other = part.get(key)
            if other is not None and other != window:
                return None
    if text_has and any(key in config for key in ("rope_scaling", "rope_parameters")):
        return None  # scaling at the parent level: which window it extends is not stated
    if "rope_parameters" in holder or not _rope_window(holder.get("rope_scaling"), window):
        return None
    return window


def _hf_config_url(url: str | None) -> bool:
    parts = _url_parts(url or "")
    return bool(parts) and parts[0].casefold() == "huggingface.co" and len(parts) == 6 \
        and parts[3] in {"raw", "resolve", "blob"} and parts[5] == "config.json"


#: Prose that states a context window: "a context length of 262,144 tokens", "1M-token context".
_CONTEXT_PROSE = re.compile(
    r"(?i)\bcontext(?:[ -](?:length|window|size))?\b[^.\n|]{0,60}?\b\d[\d,.]*\s*"
    r"(?:k\b|m\b|million\b|tokens?\b)"
    # A bare integer after a context label: "a context length of 131072", "context window: 8192".
    r"|\bcontext(?:[ -](?:length|window|size))\b[^.\n|]{0,60}?(?<![\d,.])"
    r"(?:\d{1,3}(?:,\d{3})+|\d{3,})(?![\d,]*\.\d)"
    r"|\b\d[\d,.]*\s*(?:k|m|million)?[- ]?tokens?\b[^.\n|]{0,30}?\bcontext\b"
    r"|\b(?:one|two|four)[- ]million[- ]token\b[^.\n|]{0,30}?\bcontext\b")


def lab_states_context(text: str, names: Sequence[str]) -> bool:
    """Whether a lab page states a context window in any form: a spec cell under a context
    label (abbreviated or not) or a prose statement. Broad on purpose: a stated value, however
    written, is the value the facet stores (Jamie, MODEL-558)."""
    return bool(hf_readme_context_cells(text, names)) or bool(_CONTEXT_PROSE.search(text))


class HFConfigContextExtractor:
    """``model.context_window`` from a retained ``config.json`` (``hf_config_context_window``).

    The convention (Jamie, 2026-11-25, MODEL-558): the facet stores the value the lab states,
    in prose or a spec table. A config field never overrides a stated value; it may set the
    value only when the lab states none. So this reader reads only when the claim also cites
    the same repository's README, that README was read, and it states no context window
    (``lab_states_context``). Otherwise it abstains.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="hf-config-context@1")
    fields = frozenset({"model.context_window"})

    def bound_to(self, claim: Claim, source_url: str | None) -> bool:
        return claim.field in self.fields and _hf_config_url(source_url)

    def accepts(self, text: str) -> bool:
        return _hf_config(text) is not None

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None,
                bindings: Sequence[tuple[str, str | None]] = ()) -> list[Reading]:
        """``bindings`` are the claim's other cited pages as ``(text, url)``."""
        if not self.bound_to(claim, page_url):
            return []
        config = _hf_config(text)
        subject = _hf_bound_subject(claim, text, page_url)
        if config is None or subject is None:
            return []
        repo = (_url_parts(page_url or "") or [])[1:3]
        readmes = [page for page, url in bindings if _hf_readme_url(url)
                   and [part.casefold() for part in (_url_parts(url or "") or [])[1:3]]
                   == [part.casefold() for part in repo]]
        if not readmes or any(lab_states_context(page, claim.names)
                              for page, _ in bindings):
            return []  # the lab's own statement, if any, is the value; none read, no reading
        window = hf_config_context_window(config)
        return [Reading(subject, str(window), claim.unit)] if window is not None else []


#: Declared Hub tasks whose output modality is not in doubt.
_HF_TASK_OUTPUT = {
    "sentence-similarity": "embedding",
    "feature-extraction": "embedding",
    "text-generation": "text",
    "text2text-generation": "text",
    "image-text-to-text": "text",
}
#: Declared Hub tasks that take text alone (``image-text-to-text`` names no full input set).
_HF_TEXT_INPUT_TASKS = frozenset({
    "sentence-similarity", "feature-extraction", "text-generation", "text2text-generation",
})
#: A tag, architecture or model type that names another modality: a text-only reading abstains.
_HF_NONTEXT_HINT = re.compile(
    r"(?i)image|vision|visual|video|audio|speech|multimodal|multi-modal|omni|clip|siglip"
    r"|(?:^|[-_ ])vl(?:$|[-_ ])|(?-i:VL)(?=[A-Z]|$)|conditionalgeneration|any-to-any")
#: File suffixes that hold trained weights. Any one of them in a repository is no closed reading.
_HF_WEIGHT_SUFFIX = re.compile(
    r"(?i)\.(?:safetensors|gguf|bin|pt|pth|ckpt|onnx|h5|msgpack|tflite|mlmodel|nemo|keras|npz"
    r"|ggml|mlx)$")
#: The suffixes that are weights whatever the file's name.
_HF_STRONG_WEIGHT_SUFFIX = re.compile(r"(?i)\.(?:safetensors|gguf)$")
#: Checkpoint names that are weights in the other suffixes.
_HF_WEIGHT_NAME = re.compile(
    r"(?i)(?:^|/)(?:pytorch_model|model|tf_model|flax_model|consolidated)(?:[-.]\d+(?:-of-\d+)?)*"
    r"\.(?:bin|pt|pth|h5|msgpack|ckpt)$")


def _hf_declared(text: str, page_url: str | None) -> tuple[str, list[str], list[str]] | None:
    """``(pipeline_tag, tags, architectures and model type)`` the repository declares.

    From the API JSON of the URL's own repository (its ``id`` must be that repository), or from
    a README's front matter. ``None`` when either is malformed or declares no task.
    """
    if (repo := _hf_api_repo(page_url)) is not None:
        data = _hf_json(text)
        if data is None or not isinstance(data.get("id"), str) \
                or data["id"].casefold() != "/".join(repo).casefold():
            return None
        config = data.get("config") if isinstance(data.get("config"), Mapping) else {}
        model = [*(config.get("architectures") or []), config.get("model_type") or ""]
    else:
        return None  # a README's front matter has a task tag and no structural signal
    task, tags = data.get("pipeline_tag"), data.get("tags") or []
    if not isinstance(task, str) or not isinstance(tags, list) \
            or not all(isinstance(item, str) for item in [*tags, *model]):
        return None
    return task.strip().casefold(), list(tags), list(model)


#: Text-model architecture names (the structural signal for text input).
_HF_TEXT_ARCHITECTURE = re.compile(r"(?:ForCausalLM|Model|ForMaskedLM|EncoderModel)$")
#: Files of a processor for a non-text input: a repository with one is not text-only.
_HF_PROCESSOR_FILE = re.compile(
    r"(?i)(?:^|/)(?:preprocessor_config|processor_config|image_processor\w*|video_preprocessor\w*"
    r"|feature_extractor\w*|audio\w*)\.json$")
_HF_TOKENIZER_FILE = re.compile(r"(?i)(?:^|/)tokenizer(?:_config)?\.json$|(?:^|/)tokenizer\.model$")
#: A sentence-transformers pooling module: the structural signal for embedding output.
_HF_POOLING_FILE = re.compile(r"(?i)(?:^|/)\d+_Pooling/config\.json$")


def hf_structural_modality(field: str, value: str, data: Mapping[str, Any]) -> bool:
    """Whether the repository's structure confirms the one modality its task tag gave.

    A task tag never verifies a modality on its own (MODEL-558 review). Text input needs
    every architecture to be a text model, a tokenizer file, and no processor file for another
    input. Embedding output needs a sentence-transformers pooling module. Text output needs
    every architecture to be a ``*ForCausalLM`` decoder and no pooling module."""
    config = data.get("config") if isinstance(data.get("config"), Mapping) else {}
    arch = config.get("architectures")
    siblings = data.get("siblings")
    if not isinstance(arch, list) or not arch or not all(isinstance(a, str) for a in arch) \
            or not isinstance(siblings, list):
        return False
    names = [item.get("rfilename") for item in siblings if isinstance(item, Mapping)]
    if not names or not all(isinstance(name, str) for name in names):
        return False
    pooling = any(_HF_POOLING_FILE.search(name) for name in names)
    if field == "model.input_modalities" and value == "text":
        return all(_HF_TEXT_ARCHITECTURE.search(a) for a in arch) \
            and any(_HF_TOKENIZER_FILE.search(name) for name in names) \
            and not any(_HF_PROCESSOR_FILE.search(name) for name in names)
    if field == "model.output_modalities" and value == "embedding":
        return pooling
    if field == "model.output_modalities" and value == "text":
        return all(a.endswith("ForCausalLM") for a in arch) and not pooling
    return False


def hf_task_modalities(field: str, task: str, tags: Sequence[str],
                       model: Sequence[str] = ()) -> str | None:
    """The one modality a declared task proves, as the comma list ``compare`` reads.

    A task proves at most one modality: ``text`` input for a text-only task, and one output per
    task in ``_HF_TASK_OUTPUT``. Either way it is read only when no tag, architecture or model
    type (the task itself included) names another modality. ``HFRepoMetadataExtractor`` then
    reads it only when the filed set is exactly that one modality: a task tag never establishes
    a complete set. Otherwise ``None``.
    """
    if any(_HF_NONTEXT_HINT.search(item) for item in [task, *tags, *model]):
        return None
    if field == "model.output_modalities":
        return _HF_TASK_OUTPUT.get(task)
    if field == "model.input_modalities" and task in _HF_TEXT_INPUT_TASKS:
        return "text"
    return None


#: Files that describe a repository and hold no weights.
_HF_METADATA_FILE = re.compile(
    r"(?i)(?:^|/)(?:\.gitattributes|\.gitignore|readme(?:\.md)?|license(?:\.\w+)?|licence(?:\.\w+)?"
    r"|notice(?:\.\w+)?|[\w.-]*config[\w.-]*\.json|tokenizer[\w.-]*|vocab[\w.-]*|merges\.txt"
    r"|special_tokens_map\.json|added_tokens\.json|[\w.-]*\.(?:md|txt|png|jpe?g|gif|svg|yaml|yml))$")
#: Files or tags of an adapter (LoRA, PEFT): weights for a base model, not the model's own.
_HF_ADAPTER = re.compile(r"(?i)(?:^|/)adapter_(?:config|model)[\w.-]*$|^(?:peft|lora|adapter)")


def hf_weights_openness(data: Mapping[str, Any]) -> str | None:
    """``open_weights`` or ``closed_weights`` from a Hub API JSON's file list, else ``None``.

    Read only for a public repository that is not gated (``private`` and ``gated`` both
    ``False``), is not an adapter (no ``adapter_config``/``adapter_model`` file, no ``peft``,
    ``lora`` or ``adapter`` tag) and is not metadata only (some file is neither metadata nor
    docs). Open: a ``.safetensors`` or ``.gguf`` file or a checkpoint named as weights in the
    repository's own file listing, with no ``safetensors`` census or a populated one; a census
    without such a file, or an empty census beside one, is no reading. It never reads
    ``closed_weights``: a public repository with no weight file may link to weights elsewhere.
    Everything else is no reading.
    """
    siblings = data.get("siblings")
    if not isinstance(siblings, list) or not siblings:
        return None
    names = [item.get("rfilename") for item in siblings if isinstance(item, Mapping)]
    if len(names) != len(siblings) or not all(isinstance(name, str) and name for name in names):
        return None
    tags = data.get("tags") or []
    if data.get("private") is not False or data.get("gated") is not False \
            or not isinstance(tags, list) \
            or any(_HF_ADAPTER.search(str(item)) for item in [*names, *tags]) \
            or all(_HF_METADATA_FILE.search(name) for name in names):
        return None
    census = data.get("safetensors")
    files = any(_HF_STRONG_WEIGHT_SUFFIX.search(name) or _HF_WEIGHT_NAME.search(name)
                for name in names)
    # The repository's own file listing must hold the weights: a populated census alone, or a
    # census and a listing that disagree, is no reading (MODEL-558 review, round 3).
    if files and (census is None or (isinstance(census, Mapping) and census.get("parameters"))):
        return "open_weights"
    if isinstance(census, Mapping) and census.get("parameters") and not files:
        return None
    # No weight file here is no reading: the repository may link to weights elsewhere. Only a
    # gated or absent repository plus an explicit API-only statement can support
    # ``closed_weights``, and that is not this reader's to read (MODEL-558 review).
    return None


class HFRepoMetadataExtractor:
    """Modalities and weights openness from what a Hub repository declares (MODEL-558).

    ``model.input_modalities`` and ``model.output_modalities`` are read from the declared task
    (``pipeline_tag``) in the repository's API JSON (``hf_task_modalities``), only when the
    repository's structure confirms it (``hf_structural_modality``); ``model.weights_openness``
    from the API JSON's file list (``hf_weights_openness``, open only). The URL must be the
    subject's own repository's API JSON.
    """

    actor = VerificationActor(agent=VERIFY_AGENT, model_family=DETERMINISTIC,
                              method="hf-repo-metadata@1")
    fields = frozenset({"model.input_modalities", "model.output_modalities",
                        "model.weights_openness"})

    def bound_to(self, claim: Claim, source_url: str | None) -> bool:
        if claim.field not in self.fields:
            return False
        if _hf_api_repo(source_url) is not None:
            return True
        return False

    def accepts(self, text: str) -> bool:
        return bool(text.strip())

    def _subject(self, claim: Claim, page_url: str | None) -> str | None:
        repo = _hf_api_repo(page_url)
        if repo is None:
            parts = _url_parts(page_url or "") or []
            repo = (parts[1], parts[2]) if len(parts) >= 3 else None
        if repo is None:
            return None
        qualified = [name for name in claim.names if "/" in name]
        if qualified and _published_subject("/".join(repo), qualified) is None:
            return None
        return _published_subject(repo[1], claim.names)

    def extract(self, claim: Claim, text: str, *, page_url: str | None = None) -> list[Reading]:
        if not self.bound_to(claim, page_url):
            return []
        subject = self._subject(claim, page_url)
        if subject is None:
            return []
        if claim.field == "model.weights_openness":
            data = _hf_json(text)
            repo = _hf_api_repo(page_url)
            if data is None or repo is None or not isinstance(data.get("id"), str) \
                    or data["id"].casefold() != "/".join(repo).casefold():
                return []
            value = hf_weights_openness(data)
        else:
            declared = _hf_declared(text, page_url)
            value = hf_task_modalities(claim.field, *declared) if declared else None
            data = _hf_json(text) or {}
            if value is not None and not hf_structural_modality(claim.field, value, data):
                value = None  # a task tag alone verifies nothing
            # A task proves one modality, never a complete set: a filed set that is not exactly
            # that modality is no reading (not a mismatch).
            filed = claim.value if isinstance(claim.value, list) else None
            if value is not None and (filed is None or [str(v) for v in filed] != [value]):
                value = None
        return [Reading(subject, value)] if value is not None else []


#: The readers above, which ``_readers_for`` routes by source URL.
HF_STRUCTURED_READERS = (HFConfigContextExtractor, HFRepoMetadataExtractor, HFReadmeSpecExtractor)
