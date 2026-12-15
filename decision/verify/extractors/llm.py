"""LLM completion prose extractor, cache, and CLI runner."""

from __future__ import annotations

import hashlib
import json
import os
import re
import subprocess
from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from functools import cache
from pathlib import Path
from typing import Any

from decision.model import VerificationActor
from ..comparison import _reading_subject_matches
from .key_value import _subject_sections
from .subscription_cards import _sentences
from ..identity import (
    EFFORT_LEVELS,
    _EFFORT_ALIASES,
    _condition,
    _effort_levels_in,
    _published_subject,
    normalise_name,
    split_model_cell,
)
from ..models import CONDITION_KEYS, Claim, ExtractorError, Reading, _label, _text

LLM_PROMPT = """\
You are checking a catalogue against a source. Read the source region below and
report every value it gives for "{label}", for any model.

Return only a JSON array. One object per value, with these string fields (null
when the region does not say): "subject" (the model name exactly as written),
"value" (the number or text exactly as written), "unit", "effort", "harness",
"date", "quoted_sentence" (the exact sentence containing the value) and
"condition_sentence" (the exact heading, caption or sentence that states the
effort or harness, when the quoted sentence does not).
Return [] if the region gives no such value. Do not infer, convert, combine
sentences, or use knowledge outside the source region. A quoted sentence must
appear verbatim in the source region.

A region can state a condition once for many values: in a heading such as
"Results (max reasoning effort)", or in a caption or note such as "all X results
use high effort". Give each value every condition the region states for it, unless
the region states a different condition for that value or that model.

The model being checked is published as: {names}.

Source region:
<<<
{text}
>>>
"""


class LLMCallBudgetExceededError(RuntimeError):
    """The configured live-reader call budget has been exhausted."""


class ClaudeCLICompletion:
    """Call the authenticated Claude CLI and return its assistant text."""

    def __init__(self, *, max_calls: int = 400) -> None:
        self.max_calls = max_calls
        self.calls = 0

    def __call__(self, prompt: str) -> str:
        if self.calls >= self.max_calls:
            raise LLMCallBudgetExceededError(
                f"stopped before exceeding the {self.max_calls}-call budget"
            )
        self.calls += 1
        command = [
            "claude", "-p", prompt, "--model", "claude-sonnet-5", "--effort", "low",
            "--output-format", "json",
            # S7: the prompt can hold the text of a cite-only page; keep no session transcript.
            "--no-session-persistence",
        ]
        try:
            completed = subprocess.run(
                command,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                check=False,
            )
        except OSError as exc:
            raise ExtractorError(f"Claude CLI could not start: {exc}") from exc
        if completed.returncode != 0:
            detail = completed.stderr.strip() or f"exit {completed.returncode}"
            raise ExtractorError(f"Claude CLI failed: {detail}")
        try:
            envelope = json.loads(completed.stdout)
            result = envelope["result"]
            if not isinstance(result, str):
                raise TypeError("result is not text")
        except (KeyError, TypeError, ValueError) as exc:
            raise ExtractorError(f"Claude CLI returned an invalid JSON envelope: {exc}") from exc
        return result


class LLMCache:
    """Persistent reader replies keyed by source copy, cited region, facet and the
    names the prompt asks about.

    The names are in the key because the prompt carries them: a reader answers
    mostly for the named subject, and reads a row with no subject as that one, so
    a reply for one plan or model must not answer for a sibling on the same page
    (MODEL-201). ``strict-reader-v3`` keys therefore miss every v2 reply.

    ``namespace`` keeps one reader's replies from answering for another's.
    """

    def __init__(self, root: str | Path | None = None, *, namespace: str | None = None) -> None:
        configured = os.environ.get("MODELSPEC_LLM_CACHE")
        self.root = Path(root or configured or Path.home() / ".cache/modelspec/llm-reader")
        self.namespace = namespace

    def _path(self, key: tuple[str, ...]) -> Path:
        scope = () if self.namespace is None else (self.namespace,)
        digest = hashlib.sha256(
            json.dumps(("strict-reader-v3", *scope, *key), ensure_ascii=False,
                       separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        return self.root / digest[:2] / f"{digest}.json"

    def get(self, key: tuple[str, ...]) -> str | None:
        path = self._path(key)
        return path.read_text(encoding="utf-8") if path.is_file() else None

    def put(self, key: tuple[str, ...], reply: str) -> None:
        path = self._path(key)
        path.parent.mkdir(parents=True, exist_ok=True)
        if not path.exists():
            path.write_text(reply, encoding="utf-8")


def _check_effort_is_stated(claim: Claim, row: Mapping[str, Any], text: str,
                            subjects: Sequence[str] = ()) -> None:
    """Require an effort in the value's row or an exactly owned caption.

    A generic first-line effort heading can cover the region. A heading or
    caption naming a model must name this model or one of its registered aliases.
    The reader's subject qualifier counts only when it appears as a source cell.
    """
    stated = row.get("condition_sentence")
    if isinstance(stated, str) and normalise_name(stated) not in normalise_name(text):
        raise ValueError("condition_sentence is not verbatim source text")
    level = _condition("effort", _text(row.get("effort")))
    if level not in EFFORT_LEVELS:
        return  # no level, or none this module can name: it can only mismatch a claim
    subject = _text(row.get("subject")) or claim.names[0]
    _, own_effort = split_model_cell(subject)
    if own_effort is not None and not any(
        _published_subject(cell.strip().lstrip("# "), (subject,)) is not None
        for line in text.splitlines() for cell in line.split("|")
    ):
        own_effort = None  # the qualifier is the reader's, not the source's
    quote = str(row.get("quoted_sentence") or "")
    value = str(row.get("value") or "")
    lines = [line for line in quote.splitlines() if value and value in line] or [quote]
    cells = [normalise_name(c) for line in lines for c in line.split("|")]
    if own_effort == level or any(level in _effort_levels_in(line) for line in lines) or any(
            _EFFORT_ALIASES.get(c, c) == level for c in cells
            if c in EFFORT_LEVELS or c in _EFFORT_ALIASES):
        return
    def named_subjects(sentence: str) -> list[str]:
        candidates = []
        for match in re.finditer(
            r"(?:^|[.;]\s+)(.+?)\s+(?:results?|scores?|uses?)\b", sentence, re.I
        ):
            candidate = match[1].rsplit(",", 1)[-1].strip()
            candidate = re.sub(r"^(?:all|the)\s+", "", candidate, flags=re.I)
            candidates.append(candidate)
        heading = re.fullmatch(r"(.+?)\s*[\(\[]([^\)\]]+)[\)\]]", sentence.strip())
        if heading is None:
            heading = re.fullmatch(r"(.+?)(?:\s*:\s*|\s+at\s+|\s+with\s+)(.+)",
                                   sentence.strip(), re.I)
        if heading and not candidates and _effort_levels_in(heading[2]):
            candidate = heading[1].strip().lstrip("# ")
            if normalise_name(candidate) not in {
                "comparison with frontier models", "comparison", "results", "evaluation",
                "benchmark results",
            }:
                candidates.append(candidate)
        return candidates

    def names(sentence: str, aliases: Sequence[str]) -> bool:
        return any(_published_subject(candidate, aliases) is not None
                   for candidate in named_subjects(sentence))

    first = text.strip().splitlines()[0] if text.strip() else ""
    scoped = []
    first_subjects = named_subjects(first)
    if " | " not in first and all(
        _published_subject(candidate, (*claim.names, _label(claim))) is not None
        for candidate in first_subjects
    ):
        scoped.append(first)
    if isinstance(stated, str) and (names(stated, claim.names) or (
            names(stated, (_label(claim),)) and all(
                _published_subject(candidate, (*claim.names, _label(claim))) is not None
                for candidate in named_subjects(stated)
            ))):
        scoped.append(stated)
    if not any(level in _effort_levels_in(line) for line in scoped):
        raise ValueError(f"effort {level!r} is not stated for this value in the source region")


def _llm_published_subject(claim: Claim, row: Mapping[str, Any], text: str) -> str | None:
    stated = _text(row.get("subject"))
    if stated is None:
        return None
    names = claim.names if _reading_subject_matches(stated, claim.names) else (stated,)

    def candidates(body: str) -> tuple[list[str], list[str]]:
        explicit, bare = [], []
        for line in body.splitlines():
            line = line.strip()
            if "|" in line:
                cells = [cell.strip() for cell in line.strip("| ").split("|")]
                if cells and normalise_name(cells[0]) not in {
                    _label(claim), "model", "name", "model name", "model id", "metric",
                }:
                    explicit.append(cells[0])
                bare.extend(cells)
                continue
            title = re.fullmatch(r"#{1,6}\s+(.+)", line)
            declaration = re.fullmatch(r"(?i)(?:model|model name|name)\s*:\s*(.+)", line)
            if title or declaration:
                explicit.append((title or declaration).group(1))
                continue
            for sentence in _sentences(line):
                grammar = re.match(
                    r"(?i)^(.+?)\s+(?:is|are|has|have|uses?|costs?|accepts?|supports?|"
                    r"provides?|scores?|achieves?|contains?|activates?)\b", sentence)
                if grammar:
                    name = grammar.group(1).rsplit(",", 1)[-1].strip()
                    if normalise_name(name) not in {"it", "they", "this model", "the model", "we"}:
                        explicit.append(name)
            bare.append(line)
        return explicit, bare

    def match(values: Sequence[str]) -> str | None:
        return next((value for value in values if _reading_subject_matches(value, names)), None)

    quote = str(row.get("quoted_sentence") or "")
    explicit, bare = candidates(quote)
    if explicit:
        return match(explicit)
    if published := match(bare):
        return published
    # A pronoun or a label-only quote belongs to its own section, not another
    # model's title elsewhere on the page.
    scoped_claim = replace(claim, names=tuple(names))
    sections = _subject_sections(scoped_claim, text)
    for published, lines in sections:
        if normalise_name(quote) in normalise_name("\n".join(lines)) and published:
            return published
    if len(sections) > 1 or re.search(r"(?im)^\s*#{1,6}\s+|^(?:Model|Model name|Name)\s*:", text):
        return None
    explicit, bare = candidates(text)
    return match([*explicit, *bare])


class LLMExtractor:
    """Reads prose through ``complete(prompt) -> str``, an injected model call.

    The prompt never shows the collector's value: the verifier reads independently.
    A reply that is not the requested JSON raises ``ExtractorError``.
    """

    def __init__(self, complete: Callable[[str], str], *, agent: str, model: str,
                 model_family: str, cache: LLMCache | None = None) -> None:
        self.complete = complete
        self.cache = cache
        self.actor = VerificationActor(agent=agent, model_family=model_family,
                                       method=f"llm-extract:{model}")

    def accepts(self, text: str) -> bool:
        return bool(text.strip())

    def extract(self, claim: Claim, text: str, *,
                cache_key: tuple[str, ...] | None = None) -> list[Reading]:
        prompt = LLM_PROMPT.format(label=claim.label or claim.field.replace("_", " "),
                                   names=", ".join(claim.names), text=text)
        reply, store_key = _load_reply(self.complete, self.cache, LLM_PROMPT, prompt, cache_key)
        try:
            cleaned = reply.strip()
            if cleaned.startswith("```json") and cleaned.endswith("```"):
                cleaned = cleaned[7:-3].strip()
            rows = json.loads(cleaned)
            if not isinstance(rows, list) or not all(isinstance(r, dict) for r in rows):
                raise ValueError("not a list of objects")
            subjects = [split_model_cell(str(r["subject"]))[0] for r in rows if r.get("subject")]
            for row in rows:
                quote = row.get("quoted_sentence")
                if not isinstance(quote, str) or not quote.strip():
                    raise ValueError("quoted_sentence is missing or is not verbatim source text")
                if claim.field in {"offering.api_model_id", "offering.router_slug"}:
                    if " ".join(quote.split()) not in " ".join(text.split()):
                        raise ValueError("quoted_sentence is not verbatim source text")
                    identifier = _text(row.get("value"))
                    if identifier is not None and re.search(
                        rf"(?<![\w./:@+-]){re.escape(identifier)}"
                        r"(?=$|[^\w./:@+-]|\.(?=\s|$))", quote,
                    ) is None:
                        raise ValueError("identifier is not stated literally in quoted_sentence")
                elif normalise_name(quote) not in normalise_name(text):
                    raise ValueError("quoted_sentence is missing or is not verbatim source text")
                _check_effort_is_stated(claim, row, text, subjects)
            readings = [
                Reading(subject=_llm_published_subject(claim, r, text),
                        value=_text(r.get("value")),
                        unit=_text(r.get("unit")),
                        conditions={k: _text(r.get(k)) for k in CONDITION_KEYS})
                for r in rows
            ]
            if not rows:
                published = next((subject for name in claim.names
                                  if (subject := _llm_published_subject(
                                      claim, {"subject": name, "quoted_sentence": text}, text))), None)
                readings = [Reading(subject=published, value=None)]
            if self.cache is not None and store_key:
                self.cache.put(store_key, reply)
            return readings
        except ValueError as exc:
            raise ExtractorError(f"unparseable reply from {self.actor.method}: {exc}") from exc


def _load_reply(complete: Callable[[str], str], cache: LLMCache | None, template: str,
                prompt: str, cache_key: tuple[str, ...] | None, *,
                bound: str = "") -> tuple[str, tuple[str, ...] | None]:
    """A cached reply, or a fresh ``complete(prompt)``.

    The stored key includes a hash of ``template``. The licence reader also
    passes ``bound``, the reading rule, the facet definition and the allowed
    values that were filled into the prompt. A change to any of them asks
    again. The caller stores the reply only after it parses.
    """
    store_key = None
    if cache_key:
        material = template if not bound else f"{template}\n{bound}"
        digest = hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]
        store_key = (f"prompt:{digest}", *cache_key)
    reply = cache.get(store_key) if cache is not None and store_key else None
    if reply is None:
        reply = complete(prompt)
    return reply, store_key
