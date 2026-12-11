"""MODEL-646: the card record a template @2 read files (docs/design/proof-of-a-value.md, 9.8,
9.9, 9.12).

``proof_record`` makes the fact and its ``derivation.cited_change`` block from the answers of
one logged read (a value both readers proved, a value one proved that the other confirmed, or
an agreed silence): ``cited_change._record``'s shape, with the template, the epoch and the line
hash of the logged read it rests on (``agreement``), and after a confirmed found-by-one the line
hash of the confirmation (``confirm``). Each reader keeps its identity, code's value, the
reader's own value only when it is a value of the fact (``cited_reader.kept_reader_value``),
the result, the rule, the prompt hash, the manifest and its spans.

For a page whose host does not let us keep copies the block holds each span's role, line
number and length only: no words and no hash of a span. For a page whose host lets us keep
copies each span also holds its ``sha256``, and each reader holds, for each of its spans, the
words it gave for that span (``words``), so a person can review the fill by reading them: a
quote or a support line the check found on no line has no span and is written nowhere.
``words_problem`` checks each word against its span's hash.

A proof block is internal: ``owner_ruling.has_internal`` is true for it (``is_proof``), and the
fact is served without it. Its rule is none of the @1 rules, and ``held_list._gate_shaped``,
``reconfirmation.is_reconfirmation``, ``retained_correction.is_correction`` and
``retained_correction.is_confirmation`` do not take it for one of their blocks.

Nothing in ``decision/`` or ``pipeline/`` imports this module at module scope.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime
from typing import TYPE_CHECKING, Any

from pydantic import JsonValue

if TYPE_CHECKING:
    from decision.cited_reader import ProofAnswer
    from decision.proof import Span

#: A proof filed from a page whose host does not let us keep copies.
PROOF_RULE = "proof-cited-change@1"
#: A proof filed from a page whose host lets us keep copies.
PROOF_RETAINED_RULE = "proof-retained@1"
DECIDED_BY = "Jamie 2026-12-09 (MODEL-646)"
#: Every proof rule, of any version, starts so; no @1 rule does.
_PROOF_PREFIX = "proof-"
_HEX64 = re.compile(r"[0-9a-f]{64}")
#: The keys ``proof_record`` writes, at each level of the block: ``words_problem`` refuses any
#: other.
_BLOCK_KEYS = frozenset({"rule", "decided_by", "template", "read_date", "sha256", "text_sha256",
                         "url", "epoch", "agreement", "previous_value", "previous_sources",
                         "resolved_urls", "readers", "confirm", "found_by_one_confirmed"})
_READER_KEYS = frozenset({"reader_id", "family", "version", "value", "reader_value", "proof",
                          "rule", "prompt_sha256", "manifest", "spans", "reader_value_kept",
                          "words"})
_SPAN_KEYS = frozenset({"role", "line", "length"})
#: The block's keys that hold a sha256, and those that hold a line's ``line_hash``.
_BLOCK_HASHES = ("sha256", "text_sha256")
_BLOCK_LINE_HASHES = ("agreement", "confirm")
_LINE_HASH = re.compile(r"sha256:[0-9a-f]{64}")
_MANIFEST_KEYS = frozenset({"template", "fields", "input_sha256"})
_AT = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}\+00:00")


def _hex(value: object) -> bool:
    """``value`` is 64 lowercase hex digits."""
    return isinstance(value, str) and _HEX64.fullmatch(value) is not None


def _block(fact: object) -> Mapping[str, Any] | None:
    derivation = fact.get("derivation") if isinstance(fact, Mapping) else None
    block = derivation.get("cited_change") if isinstance(derivation, Mapping) else None
    return block if isinstance(block, Mapping) else None


def is_proof(fact: Mapping[str, Any]) -> bool:
    """The fact (or record) carries a cited-change block whose rule is a proof rule: one that
    starts ``proof-``, as ``PROOF_RULE`` and ``PROOF_RETAINED_RULE`` do."""
    block = _block(fact)
    rule = block.get("rule") if block is not None else None
    return isinstance(rule, str) and rule.startswith(_PROOF_PREFIX)


def words_problem(block: Mapping[str, Any], retaining: bool) -> str | None:
    """Why the words and span hashes a proof block holds are not those of its kind of page, or
    ``None``. Only ``retaining is True`` is a page whose host lets us keep copies.

    On any page: a key that ``proof_record`` does not write, in the block, a reader, a span (a
    ``sha256`` is a span's key only on a page we may keep) or a manifest; a block ``sha256`` or
    ``text_sha256``, or a reader's ``prompt_sha256``, that is not 64 lowercase hex digits; an
    ``agreement`` or ``confirm`` that is not ``sha256:`` and 64 lowercase hex digits (a
    ``quarantine_clearing.line_hash``); a manifest that is not a mapping of exactly
    ``template``, ``fields`` and ``input_sha256``, whose ``template`` is not ``TEMPLATE_V2``,
    whose ``fields`` are not ``INPUT_FIELDS_V2``, or whose ``input_sha256`` names a field that
    is not one of them or holds a value that is not 64 lowercase hex digits. On a page we may
    not keep: a reader with ``words``, or a span with a ``sha256``. On a page we may keep: a
    span whose ``sha256`` is not 64 lowercase hex digits, a reader with spans and no
    ``words``, a word that is not ``{role, text}`` with text, two words of one role, a word
    with not exactly one span of its role, a word whose ``sha256(fold(text))`` is not its
    span's hash, or a span with no word of its role. A reader with no spans may have
    ``words`` ``[]`` or none."""
    from decision.cited_reader import INPUT_FIELDS_V2, TEMPLATE_V2, sha256
    from decision.page_lines import fold

    if not isinstance(block, Mapping):
        return "the block is not a mapping"
    if not set(block) <= _BLOCK_KEYS:
        return "the block holds a key a proof block does not have"
    if not all(_hex(block[key]) for key in _BLOCK_HASHES if key in block) \
            or not all(isinstance(block[key], str) and _LINE_HASH.fullmatch(block[key])
                       for key in _BLOCK_LINE_HASHES if key in block):
        return "a hash of the block is not a sha256"
    readers = block.get("readers")
    if not isinstance(readers, list) or not all(isinstance(r, Mapping) for r in readers):
        return "the block's readers are not a list of readers"
    keeps = retaining is True
    span_keys = _SPAN_KEYS | {"sha256"} if keeps else _SPAN_KEYS
    for at, reader in enumerate(readers):
        if not set(reader) <= _READER_KEYS:
            return f"reader {at}: a key a proof block's reader does not have"
        if "prompt_sha256" in reader and not _hex(reader["prompt_sha256"]):
            return f"reader {at}: its prompt hash is not a sha256"
        if "manifest" in reader:
            manifest = reader["manifest"]
            if not isinstance(manifest, Mapping) or set(manifest) != _MANIFEST_KEYS \
                    or manifest["template"] != TEMPLATE_V2 \
                    or manifest["fields"] != list(INPUT_FIELDS_V2):
                return f"reader {at}: a manifest that is not a template @2 manifest"
            hashes = manifest["input_sha256"]
            if not isinstance(hashes, Mapping) or not set(hashes) <= set(INPUT_FIELDS_V2):
                return f"reader {at}: a manifest hash of a field the template does not have"
            if not all(_hex(value) for value in hashes.values()):
                return f"reader {at}: a manifest hash that is not a sha256"
        spans = reader.get("spans")
        if not isinstance(spans, list) or not all(isinstance(s, Mapping) for s in spans):
            return f"reader {at}: its spans are not a list of spans"
        if any("sha256" in span for span in spans) and not keeps:
            return f"reader {at}: a span hash on a block of a page whose host we may not keep"
        if not all(set(span) <= span_keys for span in spans):
            return f"reader {at}: a key a proof block's span does not have"
        if not keeps:
            if "words" in reader:
                return f"reader {at}: words on a block of a page whose host we may not keep"
            continue
        if not all(_hex(span.get("sha256")) for span in spans):
            return f"reader {at}: a span with no sha256"
        if spans and "words" not in reader:
            return f"reader {at}: spans and no words"
        words = reader.get("words", [])
        if not isinstance(words, list):
            return f"reader {at}: its words are not a list"
        roles: set[str] = set()
        for word in words:
            if not isinstance(word, Mapping) or set(word) != {"role", "text"} \
                    or not isinstance(word["role"], str) or not isinstance(word["text"], str):
                return f"reader {at}: a word that is not a role and its text"
            if word["role"] in roles:
                return f"reader {at}: two words of the role {word['role']!r}"
            roles.add(word["role"])
            own = [span for span in spans if span.get("role") == word["role"]]
            if len(own) != 1:
                return f"reader {at}: a word of the role {word['role']!r} with no one span of it"
            if sha256(fold(word["text"])) != own[0]["sha256"]:
                return f"reader {at}: the {word['role']} word does not hash to its span"
        if any(span.get("role") not in roles for span in spans):
            return f"reader {at}: a span with no word of its role"
    return None


def _span(span: Span, keeps: bool) -> dict[str, JsonValue]:
    out: dict[str, JsonValue] = {"role": span.role, "line": span.line, "length": span.length}
    if keeps:
        out["sha256"] = span.sha256
    return out


def _words(answer: ProofAnswer) -> list[dict[str, JsonValue]]:
    """The reader's words for each of its spans, as it gave them: its quote for the quote span,
    and for a header or heading span the support line whose folded text hashes to it."""
    from decision.cited_reader import sha256
    from decision.page_lines import fold

    out: list[dict[str, JsonValue]] = []
    for span in answer.checked.spans:
        if span.role == "quote":
            text = answer.answer.quote
        else:
            text = next((line for line in answer.answer.support
                         if sha256(fold(line)) == span.sha256), None)
        if not isinstance(text, str):
            raise ValueError(f"{answer.reader_id}: no words of its own for its {span.role} span")
        out.append({"role": span.role, "text": text})
    return out


def _reader(answer: ProofAnswer, facet_id: str, keeps: bool) -> dict[str, JsonValue]:
    from decision.cited_reader import kept_reader_value

    kept, reader_value = kept_reader_value(answer.answer.value, facet_id)
    checked = answer.checked
    out: dict[str, JsonValue] = {
        "reader_id": answer.reader_id, "family": answer.family, "version": answer.version,
        "value": checked.value, "reader_value": reader_value, "proof": checked.status,
        "rule": checked.rule, "prompt_sha256": answer.prompt_sha256,
        "manifest": dict(answer.manifest),
        "spans": [_span(span, keeps) for span in checked.spans]}
    if not kept:
        out["reader_value_kept"] = False
    if keeps:
        out["words"] = _words(answer)
    return out


def _logged(line: str) -> dict[str, Any] | None:
    import json

    try:
        entry = json.loads(line)
    except (ValueError, RecursionError):
        return None
    return entry if isinstance(entry, dict) else None


def _utc_second(value: object) -> bool:
    """``value`` is a UTC time to the second, as ``read_page_v2`` and ``confirm_quote`` write
    ``at``: ``YYYY-MM-DDTHH:MM:SS+00:00``."""
    if not isinstance(value, str) or not _AT.fullmatch(value):
        return False
    try:
        datetime.fromisoformat(value)
    except ValueError:
        return False
    return True


def _agreement_problem(agreement_line: str, agreement: dict[str, Any] | None, *, subject: str,
                       facet_id: str, url: str, epoch: str, page_bytes: bytes, prompt_sha: str,
                       answers: Sequence[ProofAnswer], outcome: str, keeps: bool) -> str | None:
    """Why ``agreement_line`` (parsed: ``agreement``) is not the text ``read_page_v2`` appends
    for ``answers`` read from ``page_bytes`` at ``url`` for ``subject``, ``facet_id`` and
    ``epoch`` under the prompt whose hash is ``prompt_sha``. The values ``read_page_v2`` takes
    from its caller are taken from the line once they have the shape it writes: ``at``,
    ``region_sha256``, ``filed_value`` and ``own_fetch``."""
    from decision.cited_reader import (
        _AGREED_V2,
        _KIND_V2,
        TEMPLATE_V2,
        _dumped,
        _proof_reader,
        kept_reader_value,
        sha256,
        text_sha256,
    )

    if agreement is None:
        return "the agreement line is not a JSON object"
    if not _utc_second(agreement.get("at")):
        return "the agreement line's time is not a UTC time to the second"
    if "region_sha256" in agreement and not _hex(agreement["region_sha256"]):
        return "the agreement line's region hash is not a sha256"
    if "filed_value" in agreement and not kept_reader_value(agreement["filed_value"],
                                                            facet_id)[0]:
        return "the agreement line's filed value is not a value of the fact"
    if "own_fetch" in agreement and agreement["own_fetch"] is not True:
        return "the agreement line's own_fetch is not true"
    entry: dict[str, Any] = {
        "template": TEMPLATE_V2, "subject": subject, "facet": facet_id, "url": url,
        "epoch": epoch, "page_sha256": sha256(page_bytes), "text_sha256": text_sha256(page_bytes),
        "prompt_sha256": prompt_sha, "at": agreement["at"], "complete": True, "harness": True,
        "agreed": _AGREED_V2.get(outcome), "outcome": outcome,
        "readers": [_proof_reader(a, a.answer, a.checked, facet_id, keeps) for a in answers],
        "agreed_value": answers[0].checked.value if outcome == "filed" else None}
    for key in ("region_sha256", "filed_value", "own_fetch"):
        if key in agreement:
            entry[key] = agreement[key]
    if outcome in _KIND_V2:
        entry["kind"] = _KIND_V2[outcome]
    if agreement_line != _dumped(entry):
        return "the agreement line is not the line read_page_v2 writes for these answers"
    return None


def _confirmation_problem(confirm_line: str, agreement_line: str, *, subject: str,
                          subject_name: str, facet_id: str, url: str, epoch: str,
                          page_bytes: bytes, answers: Sequence[ProofAnswer]) -> str | None:
    """Why ``confirm_line`` is not the text ``confirm_quote`` appends when the reader of
    ``answers`` that did not prove says yes to the proved reader's quote and support lines, as
    it gave them, for the read whose line is ``agreement_line``. ``at`` and ``own_fetch`` are
    taken from the line once they have the shape ``confirm_quote`` writes."""
    from decision.cited_reader import (
        CONFIRM_TEMPLATE,
        _dumped,
        build_confirm_prompt,
        sha256,
        text_sha256,
    )
    from decision.quarantine_clearing import line_hash

    entry = _logged(confirm_line)
    if entry is None:
        return "the confirmation line is not a JSON object"
    if not _utc_second(entry.get("at")):
        return "the confirmation line's time is not a UTC time to the second"
    if "own_fetch" in entry and entry["own_fetch"] is not True:
        return "the confirmation line's own_fetch is not true"
    proved = next(a for a in answers if a.checked.status == "proved")
    missed = next(a for a in answers if a.checked.status != "proved")
    prompt = build_confirm_prompt(url=url, facet_id=facet_id, subject_name=subject_name,
                                  page_bytes=page_bytes, quote=proved.answer.quote,
                                  support=proved.answer.support)
    expected: dict[str, Any] = {
        "template": CONFIRM_TEMPLATE, "kind": "confirm", "subject": subject, "facet": facet_id,
        "url": url, "epoch": epoch, "page_sha256": sha256(page_bytes),
        "text_sha256": text_sha256(page_bytes), "prompt_sha256": sha256(prompt),
        "at": entry["at"], "read": line_hash(agreement_line),
        "confirmer": {"reader_id": missed.reader_id, "family": missed.family,
                      "version": missed.version},
        "states": True}
    if "own_fetch" in entry:
        expected["own_fetch"] = True
    if confirm_line != _dumped(expected):
        return "the confirmation line is not the line confirm_quote writes for this read"
    return None


def _texts(items: object) -> bool:
    return not isinstance(items, (str, bytes)) and isinstance(items, Sequence) \
        and all(isinstance(item, str) for item in items)


def _callers_error(subject: str, subject_name: str, facet_id: str, value: JsonValue,
                   state: str, row: Mapping[str, Any], read_at: datetime, page_bytes: bytes,
                   answers: Sequence[ProofAnswer], epoch: str, agreement_line: str,
                   confirm_line: str | None, previous_sources: Sequence[str],
                   resolved: Sequence[str], retaining: bool) -> str | None:
    from decision.cited_change import _classed_retaining
    from decision.cited_reader import (
        ProofAnswer,
        build_prompt_v2,
        canonical,
        input_manifest_v2,
        sha256,
        two_readers_problem,
    )
    from decision.fact_state import has_value, is_state
    from decision.proof import Span, outcome_of

    if not isinstance(retaining, bool):
        return "retaining is not true or false"
    if not isinstance(row, Mapping) or not isinstance(row.get("url"), str):
        return "the source row names no URL"
    classed = _classed_retaining(row["url"])
    if retaining and classed is not True:
        return "retaining is set for a page whose host we may not keep"
    if not retaining and classed is True:
        return "retaining is not set for a page whose host lets us keep copies"
    if not isinstance(subject_name, str):
        return "subject_name is not text"
    if not isinstance(read_at, datetime) or read_at.tzinfo is None:
        return "the read time is missing or naive"
    if not isinstance(page_bytes, bytes):
        return "page_bytes is not bytes"
    if not isinstance(agreement_line, str) or not (confirm_line is None
                                                   or isinstance(confirm_line, str)):
        return "a logged line is not text"
    if not _texts(previous_sources):
        return "previous_sources is not a sequence of text"
    if not _texts(resolved):
        return "resolved is not a sequence of text"
    if isinstance(answers, (str, bytes)) or not isinstance(answers, Sequence) \
            or len(answers) != 2 or not all(isinstance(a, ProofAnswer) for a in answers):
        return "a proof rests on exactly two checked answers"
    wrong = two_readers_problem(answers)
    if wrong is not None:
        return wrong
    for answer in answers:
        spans = answer.checked.spans
        if not isinstance(spans, tuple) or not all(isinstance(s, Span) for s in spans):
            return f"{answer.reader_id}: its spans are not spans"
        if not retaining and any(s.sha256 is not None for s in spans):
            return f"{answer.reader_id}: a span hash for a page whose host we may not keep"
        if retaining and not all(isinstance(s.sha256, str) and _HEX64.fullmatch(s.sha256)
                                 for s in spans):
            return f"{answer.reader_id}: a span with no hash for a page whose host lets us keep" \
                " copies"
    shown = dict(url=row["url"], facet_id=facet_id, subject_name=subject_name,
                 page_bytes=page_bytes)
    try:
        manifest = input_manifest_v2(**shown)
        prompt_sha = sha256(build_prompt_v2(**shown))
    except KeyError:
        return "the fact is not in the registry"
    for answer in answers:
        if answer.manifest != manifest:
            return f"{answer.reader_id}: its manifest is not the template @2 manifest of this" \
                " page, fact and name"
        if answer.prompt_sha256 != prompt_sha:
            return f"{answer.reader_id}: its prompt hash is not that of the template @2 prompt" \
                " of this page, fact and name"
    outcome = outcome_of([a.checked for a in answers], facet_id)
    read = dict(subject=subject, facet_id=facet_id, url=row["url"], epoch=epoch,
                page_bytes=page_bytes)
    wrong = _agreement_problem(agreement_line, _logged(agreement_line), **read,
                               prompt_sha=prompt_sha, answers=answers, outcome=outcome,
                               keeps=retaining)
    if wrong is not None:
        return wrong
    if confirm_line is not None:
        if outcome != "found_by_one":
            return f"a read whose outcome is {outcome!r} has no confirmation"
        wrong = _confirmation_problem(confirm_line, agreement_line, **read,
                                      subject_name=subject_name, answers=answers)
        if wrong is not None:
            return wrong
    elif outcome == "silence":
        if value is not None:
            return "an agreed silence files no value"
        if not is_state(state, "not_disclosed"):
            return "an agreed silence files only the not-disclosed state"
        return None
    elif outcome != "filed":
        return f"a read whose outcome is {outcome!r} files nothing without a confirmation"
    if canonical(value, facet_id) != canonical(_proved(answers), facet_id):
        return "the value is not the proved value"
    if not has_value(state):
        return "a proved value is filed only in a state that holds a value"
    return None


def _proved(answers: Sequence[ProofAnswer]) -> JsonValue:
    """Code's value of the answer that proved, or ``None`` when none did."""
    return next((a.checked.value for a in answers if a.checked.status == "proved"), None)


def proof_record(*, subject: str, subject_name: str, facet_id: str, value: JsonValue,
                 state: str, row: Mapping[str, Any], source_id: str, read_at: datetime,
                 page_bytes: bytes, answers: Sequence[ProofAnswer], epoch: str,
                 agreement_line: str, confirm_line: str | None, previous: JsonValue,
                 previous_sources: Sequence[str], resolved: Sequence[str],
                 retaining: bool) -> dict[str, JsonValue]:
    """The record of a proved value or an agreed silence, in ``cited_change._record``'s shape,
    with its proof block.

    ``answers`` are the two ``cited_reader.ProofAnswer`` of the read whose exact logged text is
    ``agreement_line``; ``confirm_line`` is the exact text of its confirmation line, or ``None``;
    ``subject_name`` is the name the readers were shown.
    The block holds ``agreement`` and, given a confirmation, ``confirm`` (each a
    ``quarantine_clearing.line_hash``) and ``found_by_one_confirmed``. On a page whose host
    lets us keep copies (``retaining``) each span holds its ``sha256`` and each reader its
    ``words``; on any other page neither. The record's ``value`` is the proved value as code
    read it from the answers.

    Raises ``ValueError`` unless ``retaining`` is a bool, true exactly when the page's host is
    one whose text the engine may keep (``cited_change._classed_retaining`` true; a host it
    cannot class is not one); the read time is zoned; the page is bytes and the lines are
    text; ``previous_sources`` and ``resolved`` are sequences of text, not text itself; there
    are exactly two ``ProofAnswer`` of two distinct readers
    (``cited_reader.two_readers_problem``); ``subject_name`` is text; no span holds a
    ``sha256`` when ``retaining`` is false, and every span holds one when it is true; each
    answer's manifest is ``cited_reader.input_manifest_v2`` and its prompt hash the sha256 of
    ``cited_reader.build_prompt_v2``, for ``row["url"]``, ``facet_id``, ``subject_name`` and
    ``page_bytes``; ``agreement_line`` is, byte for byte, the line ``read_page_v2`` appends for
    these answers read from these bytes at ``row["url"]`` for ``subject``, ``facet_id`` and
    ``epoch``: its reader entries are those ``cited_reader._proof_reader`` makes from the
    answers, and of the values ``read_page_v2`` takes from its caller, ``at`` is a UTC time to
    the second, ``region_sha256`` is absent or 64 lowercase hex digits, ``filed_value`` is
    absent or a value ``cited_reader.kept_reader_value`` keeps for the fact, and ``own_fetch``
    is absent or true; and the record is one of exactly three:

    * a ``filed`` read and no confirmation line: ``value`` is the proved value and ``state``
      holds a value;
    * a ``found_by_one`` read and its confirmation line: the line is, byte for byte, the line
      ``confirm_quote`` appends when the reader that did not prove says yes (``states`` true)
      to the proved reader's quote and support lines as it gave them, for the read whose line
      is ``agreement_line``: its ``read`` is that line's hash, its ``confirmer`` that reader's
      ``reader_id``, ``family`` and ``version``, its ``prompt_sha256`` the sha256 of
      ``cited_reader.build_confirm_prompt``, its ``at`` a UTC time to the second, and its
      ``own_fetch`` absent or true; ``value`` is the proved value and ``state`` holds a
      value;
    * a ``silence`` read and no confirmation line (an agreed silence): ``value`` is ``None``
      and ``state`` is the not-disclosed state. Both readers are silent, so the block holds no
      span and no word."""
    from decision.cited_reader import TEMPLATE_V2, sha256, text_sha256
    from decision.quarantine_clearing import line_hash

    wrong = _callers_error(subject, subject_name, facet_id, value, state, row, read_at,
                           page_bytes, answers, epoch, agreement_line, confirm_line,
                           previous_sources, resolved, retaining)
    if wrong is not None:
        raise ValueError(wrong)
    page_sha = sha256(page_bytes)
    block: dict[str, JsonValue] = {
        "rule": PROOF_RETAINED_RULE if retaining else PROOF_RULE,
        "decided_by": DECIDED_BY,
        "template": TEMPLATE_V2,
        "read_date": read_at.astimezone(UTC).date().isoformat(),
        "sha256": page_sha,
        "text_sha256": text_sha256(page_bytes),
        "url": row["url"],
        "epoch": epoch,
        "agreement": line_hash(agreement_line),
        "previous_value": previous,
        "previous_sources": list(previous_sources),
        "resolved_urls": list(resolved),
        "readers": [_reader(answer, facet_id, retaining) for answer in answers],
    }
    if confirm_line is not None:
        block["confirm"] = line_hash(confirm_line)
        block["found_by_one_confirmed"] = True
    problem = words_problem(block, retaining)
    if problem is not None:
        raise ValueError(problem)
    return {
        "subject": subject,
        "facet": facet_id,
        "value": _proved(answers),
        "state": state,
        "resolution": "cited",
        "source": {
            "source_id": source_id,
            "snapshot_ref": f"sha256:{page_sha}",
            "retrieved_at": read_at.astimezone(UTC).replace(microsecond=0).isoformat(),
            "cited_regions": [r["id"] for r in row.get("cited_regions") or []] or ["page"],
        },
        "derivation": {"cited_change": block},
    }
