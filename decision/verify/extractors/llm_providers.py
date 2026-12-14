"""Claude CLI and Ollama/Mistral extractor factories."""

from __future__ import annotations

import json
import os
import urllib.request
from collections.abc import Callable
from functools import cache

from .licence_terms import LicenceExtractor
from .llm import ClaudeCLICompletion, LLMCache, LLMCallBudgetExceededError, LLMExtractor
from ..models import ExtractorError

def claude_extractor(*, cache: LLMCache | None = None,
                     complete: Callable[[str], str] | None = None,
                     max_calls: int = 400) -> LLMExtractor:
    """The independent Claude Sonnet reader used by ``modelspec verify``."""
    return LLMExtractor(
        complete or ClaudeCLICompletion(max_calls=max_calls),
        agent="claude-cli",
        model="claude-sonnet-5",
        model_family="anthropic",
        cache=cache or LLMCache(),
    )


OLLAMA_URL = "http://100.127.37.30:11434/api/chat"
MISTRAL_MODEL = "mistral-large:123b-instruct-2411-q4_K_M"
#: The only models the ollama reader may run, each with its own model family.
#: A model is added here by a code change that is reviewed, never by
#: configuration; the family is the lab that trained it and is never
#: ``anthropic`` (a Claude collector would make it a false second key).
_OLLAMA_READER_IDS = {
    "gpt-oss:120b": "openai",
    "gpt-oss:20b": "openai",
    "gemma4:31b": "google",
    "gemma4:26b": "google",
    "hf.co/aj9o9/nvidia-nemotron-3.5-lightning-30b:Q4_K_M": "nvidia",
    MISTRAL_MODEL: "mistral",
}
#: Lower-cased model id -> family. The id is matched whole: no namespace, tag
#: or prefix is stripped.
APPROVED_OLLAMA_READERS = {k.lower(): v for k, v in _OLLAMA_READER_IDS.items()}
_OLLAMA_CANONICAL = {k.lower(): k for k in _OLLAMA_READER_IDS}


def ollama_reader() -> tuple[str, str]:
    """The ollama reader's ``(model, family)``, from ``APPROVED_OLLAMA_READERS``.

    ``MODELSPEC_OLLAMA_MODEL`` (unset: Mistral Large) must be an approved id,
    compared lower-cased; anything else is refused. The family is the table's.
    ``MODELSPEC_OLLAMA_FAMILY`` is not a setting: if it is set and differs, the
    reader is refused.
    """
    model = os.environ.get("MODELSPEC_OLLAMA_MODEL") or MISTRAL_MODEL
    key = model.lower()
    family = APPROVED_OLLAMA_READERS.get(key)
    if family is None:
        raise ExtractorError(
            f"ollama model {model!r} is not an approved reader: "
            f"{sorted(APPROVED_OLLAMA_READERS)}")
    declared = os.environ.get("MODELSPEC_OLLAMA_FAMILY")
    if declared and declared.lower() != family:
        raise ExtractorError(
            f"MODELSPEC_OLLAMA_FAMILY {declared!r} differs from the table's {family!r} "
            f"for {model!r}")
    return _OLLAMA_CANONICAL[key], family
#: Ollama's ``format: json`` constrains a reply to one JSON object, so a bare
#: array cannot be returned: Mistral then reports only the first value in a
#: region. This system turn asks for the array inside an object; ``LLM_PROMPT``
#: itself is sent unchanged.
OLLAMA_JSON_MODE = (
    'Your reply must be one JSON object of the form {"values": [...]}, where the '
    "array is exactly the JSON array the user asks for, with one element per value."
)


def _as_array(content: str) -> str:
    """A JSON-mode reply as the array ``LLM_PROMPT`` asks for.

    Ollama's ``format: json`` tends to wrap the array in an object, or to return
    one row bare. ``{"rows": [...]}`` (any single key) gives its array, one row
    gives a one-row array, ``{}`` gives ``[]``. Anything else is returned as is,
    for ``LLMExtractor`` to accept or refuse.
    """
    try:
        data = json.loads(content)
    except ValueError:
        return content
    if isinstance(data, dict):
        lists = [v for v in data.values() if isinstance(v, list)]
        if not data:
            data = []
        elif len(data) == 1 and len(lists) == 1:
            data = lists[0]
        elif "quoted_sentence" in data:
            data = [data]
    return json.dumps(data, ensure_ascii=False) if isinstance(data, list) else content


class OllamaChatCompletion:
    """Call a model served by ollama's ``/api/chat`` at temperature 0, in JSON mode."""

    def __init__(self, *, url: str | None = None, model: str | None = None,
                 max_calls: int = 400, timeout: float = 900) -> None:
        self.url = url or os.environ.get("MODELSPEC_OLLAMA_URL") or OLLAMA_URL
        if model is None:
            self.model = ollama_reader()[0]
        elif model.lower() in APPROVED_OLLAMA_READERS:
            self.model = _OLLAMA_CANONICAL[model.lower()]
        else:
            raise ExtractorError(
                f"ollama model {model!r} is not an approved reader: "
                f"{sorted(APPROVED_OLLAMA_READERS)}")
        self.max_calls = max_calls
        self.timeout = timeout
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        if self.calls >= self.max_calls:
            raise LLMCallBudgetExceededError(
                f"stopped before exceeding the {self.max_calls}-call budget"
            )
        self.calls += 1
        body = {
            "model": self.model,
            "messages": [{"role": "system", "content": OLLAMA_JSON_MODE},
                         {"role": "user", "content": prompt}],
            "stream": False,
            "format": "json",
            "options": {"temperature": 0},
        }
        request = urllib.request.Request(
            self.url, data=json.dumps(body).encode("utf-8"),
            headers={"Content-Type": "application/json"}, method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=self.timeout) as response:  # noqa: S310
                envelope = json.loads(response.read())
        except (OSError, ValueError) as exc:
            raise ExtractorError(f"ollama at {self.url} failed: {exc}") from exc
        try:
            content = envelope["message"]["content"]
            if not isinstance(content, str):
                raise TypeError("content is not text")
        except (KeyError, TypeError) as exc:
            raise ExtractorError(f"ollama returned an invalid chat envelope: {exc}") from exc
        return _as_array(content)


def mistral_extractor(*, cache: LLMCache | None = None,
                      complete: Callable[[str], str] | None = None,
                      max_calls: int = 400) -> LLMExtractor:
    """The local Mistral Large reader: a third model family, for Claude-collected values."""
    model, family = ollama_reader()
    return LLMExtractor(
        complete or OllamaChatCompletion(max_calls=max_calls),
        agent="ollama",
        model=model,
        model_family=family,
        # The namespace names the request shape too: a reply cached before the
        # JSON-mode system turn read only one value per region.
        cache=cache or LLMCache(namespace=f"ollama:{model}:values-object"),
    )


def claude_licence_extractor(*, cache: LLMCache | None = None,
                             complete: Callable[[str], str] | None = None,
                             max_calls: int = 400) -> LicenceExtractor:
    """Licence reader on the same Claude CLI completion as ``claude_extractor``."""
    return LicenceExtractor(
        complete or ClaudeCLICompletion(max_calls=max_calls),
        agent="claude-cli",
        model="claude-sonnet-5",
        model_family="anthropic",
        cache=cache if cache is not None else LLMCache(namespace="licence"),
    )


def mistral_licence_extractor(*, cache: LLMCache | None = None,
                              complete: Callable[[str], str] | None = None,
                              max_calls: int = 400) -> LicenceExtractor:
    """Licence reader on the same local Mistral completion as ``mistral_extractor``."""
    model, family = ollama_reader()
    return LicenceExtractor(
        complete or OllamaChatCompletion(max_calls=max_calls),
        agent="ollama",
        model=model,
        model_family=family,
        cache=cache if cache is not None else LLMCache(
            namespace=f"ollama:{model}:licence"),
    )
