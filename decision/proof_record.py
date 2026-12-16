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

``proof_problem`` is the one test the build (``decision.snapshot``), the site loader
(``pipeline.load``) and the held list (``held_list.refiled_at``) ask of a fact that claims a
proof (``claims_proof``): it binds the block to its logged line and refuses any other.

Nothing in ``decision/`` or ``pipeline/`` imports this module at module scope.
"""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from datetime import UTC, date, datetime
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
                         "resolved_urls", "readers", "confirm", "found_by_one_confirmed",
                         "silences"})
_SILENCE_ENTRY_KEYS = frozenset({"source_id", "url", "read_date", "sha256", "text_sha256",
                                 "agreement", "readers"})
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
    if "silences" in block:
        silences = block["silences"]
        if not isinstance(silences, list) or len(silences) < 2 \
                or not all(isinstance(item, Mapping) for item in silences):
            return "silences must be a list of at least two silence entries"
        for idx, item in enumerate(silences):
            if set(item) != _SILENCE_ENTRY_KEYS:
                return f"silence {idx}: unexpected or missing keys"
            if not isinstance(item["source_id"], str) or not item["source_id"] \
                    or not isinstance(item["url"], str) or not item["url"] \
                    or not isinstance(item["read_date"], str) or not item["read_date"]:
                return f"silence {idx}: source_id, url and read_date must be non-empty strings"
            if not _hex(item["sha256"]) or not _hex(item["text_sha256"]) \
                    or not (isinstance(item["agreement"], str)
                            and _LINE_HASH.fullmatch(item["agreement"])):
                return f"silence {idx}: a hash of the silence entry is not a sha256"
            s_readers = item["readers"]
            if not isinstance(s_readers, list) or len(s_readers) != 2 \
                    or not all(isinstance(r, Mapping) for r in s_readers):
                return f"silence {idx}: readers must be two reader entries"
            for rat, reader in enumerate(s_readers):
                if not set(reader) <= _READER_KEYS:
                    return f"silence {idx} reader {rat}: unknown key"
                if "prompt_sha256" in reader and not _hex(reader["prompt_sha256"]):
                    return f"silence {idx} reader {rat}: prompt hash is not a sha256"
                if "words" in reader:
                    return f"silence {idx} reader {rat}: an agreed silence holds no words"
                if reader.get("spans") != []:
                    return f"silence {idx} reader {rat}: an agreed silence holds no spans"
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
    ``answers`` that did not prove says yes to the proved reader's quote and bound support lines
    (``bound_support``), as it gave them, for the read whose line is ``agreement_line``. ``at``
    and ``own_fetch`` are taken from the line once they have the shape ``confirm_quote``
    writes."""
    from decision.cited_reader import (
        CONFIRM_TEMPLATE,
        _dumped,
        bound_support,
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
                                  support=bound_support(proved, page_bytes))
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
        input_manifest_v2,
        sha256,
        two_readers_problem,
    )
    from decision.fact_state import has_value, is_state
    from decision.proof import Span, outcome_of, value_key
    from decision.ruling_reread import region_sha256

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
    agreement = _logged(agreement_line)
    wrong = _agreement_problem(agreement_line, agreement, **read,
                               prompt_sha=prompt_sha, answers=answers, outcome=outcome,
                               keeps=retaining)
    if wrong is not None:
        return wrong
    region = region_sha256(row, page_bytes)
    if region is None or agreement.get("region_sha256") != region:
        return "the agreement line holds no region hash, or not that of the source's cited" \
            " regions on this page"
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
    if value_key(value, facet_id) != value_key(_proved(answers), facet_id):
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
    the second, ``region_sha256`` is the hash of ``row``'s cited regions on ``page_bytes``
    (``ruling_reread.region_sha256``; a row whose regions cannot be read files no proof),
    ``filed_value`` is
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


def _silence_reader_from_line(entry: Mapping[str, Any], prompt_sha: str) -> dict[str, JsonValue]:
    """Copy a logged @2 silent reader entry into a proof-block reader dict (no words/spans)."""
    out = {k: v for k, v in entry.items() if k not in _LINE_ONLY}
    out["prompt_sha256"] = prompt_sha
    return out


def silence_refusal_reason(refusals: Sequence[str], *, subject: str, facet: str, epoch: str,
                           source_id: str, read_at: datetime,
                           next_read_at: datetime | None = None,
                           sources: Mapping[str, str] | None = None,
                           url: str | None = None) -> str | None:
    """Return ``page_truncated`` or ``page_too_short`` when ``refusals`` holds a gate refusal of
    that kind for ``(subject, facet, epoch)`` covering this silent page, logged at or after
    ``read_at`` (and before ``next_read_at`` when a strictly later read of the same page exists;
    a same-second refusal at ``read_at`` still refuses even when ``next_read_at == read_at``).

    Matches when ``ref.source_id == source_id``, or (when ``sources`` is given) when the refusal's
    ``source_id`` resolves to the same URL as this silent page, or when the refusal's ``source_id``
    is absent from ``sources`` (failing closed so renaming/deleting a source ID cannot launder a
    rejected page)."""
    from decision.cited_change import SILENCE_PAGE_REFUSALS
    from decision.hold_evidence import REFUSAL_FIELDS, REFUSAL_RULE
    from decision.owner_ruling import loads
    from decision.quarantine_clearing import _at

    silence_url = (
        url if url is not None else (sources.get(source_id) if sources is not None else None)
    )
    for raw in refusals:
        if not isinstance(raw, str) or not raw.strip():
            continue
        try:
            ref = loads(raw)
        except ValueError:
            continue
        if not isinstance(ref, Mapping) or set(ref) != set(REFUSAL_FIELDS) \
                or ref.get("rule") != REFUSAL_RULE or ref.get("kind") != "refusal":
            continue
        reason = ref.get("reason")
        if reason not in SILENCE_PAGE_REFUSALS:
            continue
        if (ref.get("subject"), ref.get("facet"), ref.get("epoch")) != (subject, facet, epoch):
            continue
        ref_at = _at(ref.get("at"))
        if ref_at is None or ref_at < read_at:
            continue
        if next_read_at is not None and ref_at >= next_read_at and ref_at != read_at:
            continue
        ref_sid = ref.get("source_id")
        if ref_sid == source_id:
            return str(reason)
        if sources is not None:
            ref_url = sources.get(ref_sid) if isinstance(ref_sid, str) else None
            if ref_url is None:
                return str(reason)
            if silence_url is not None and ref_url == silence_url:
                return str(reason)
    return None


def proof_not_disclosed_record(*, subject: str, facet_id: str, epoch: str,
                               entries: Sequence[Mapping[str, Any]], previous: JsonValue,
                               previous_sources: Sequence[str]) -> dict[str, JsonValue]:
    """The multi-page ``not_disclosed`` proof record built from two or more logged template @2
    agreed-silence lines on distinct registered pages (MODEL-646 / MODEL-645 §8.6).

    Each item of ``entries`` holds ``source_id``, ``row`` (the source-registry mapping), ``line``
    (exact raw attempt-log line) and ``entry`` (the parsed line). Raises ``ValueError`` on any
    invariant breach."""
    from decision.cited_change import _classed_retaining
    from decision.cited_reader import TEMPLATE_V2
    from decision.proof import _counted
    from decision.quarantine_clearing import _at, line_hash
    from decision.retention import cite_only_status

    if isinstance(previous_sources, (str, bytes)) or not isinstance(previous_sources, Sequence) \
            or not all(isinstance(s, str) for s in previous_sources):
        raise ValueError("previous_sources must be a sequence of text")
    if not isinstance(entries, Sequence) or len(entries) < 2:
        raise ValueError("a multi-page not_disclosed proof requires at least two silent pages")
    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    seen_page_shas: set[str] = set()
    seen_text_shas: set[str] = set()
    silences: list[dict[str, JsonValue]] = []
    sources_out: list[dict[str, JsonValue]] = []
    all_retaining = True
    for item in entries:
        sid = item.get("source_id")
        row = item.get("row")
        raw = item.get("line")
        logged = item.get("entry")
        if not isinstance(sid, str) or not sid or not isinstance(row, Mapping) \
                or not isinstance(raw, str) or not isinstance(logged, Mapping):
            raise ValueError("each silence entry must provide source_id, row, line and entry")
        url = row.get("url")
        if not isinstance(url, str) or not url:
            raise ValueError(f"{sid}: source has no URL")
        if sid in seen_ids or url in seen_urls:
            raise ValueError("silence entries must name distinct sources and page addresses")
        seen_ids.add(sid)
        seen_urls.add(url)
        if cite_only_status(url) is None:
            raise ValueError(f"{sid}: page host is unclassed or unreadable")
        if _classed_retaining(url) is not True:
            all_retaining = False
        if not _counted(logged) or logged.get("outcome") != "silence" \
                or logged.get("agreed") is not True or logged.get("kind") != "silent":
            raise ValueError(f"{sid}: logged line is not a complete @2 agreed silence")
        if (logged.get("subject"), logged.get("facet"), logged.get("epoch"), logged.get("url")) \
                != (subject, facet_id, epoch, url):
            raise ValueError(f"{sid}: logged line does not match subject, facet, epoch and URL")
        page_sha, text_sha = logged.get("page_sha256"), logged.get("text_sha256")
        prompt_sha = logged.get("prompt_sha256")
        if not (_hex(page_sha) and _hex(text_sha) and _hex(prompt_sha)
                and _hex(logged.get("region_sha256"))):
            raise ValueError(f"{sid}: logged line is missing required sha256 digests")
        if str(page_sha) in seen_page_shas or str(text_sha) in seen_text_shas:
            raise ValueError("silence entries must have distinct page and text hashes")
        seen_page_shas.add(str(page_sha))
        seen_text_shas.add(str(text_sha))
        read_at = _at(logged.get("at"))
        if read_at is None:
            raise ValueError(f"{sid}: logged line has no zoned timestamp")
        readers = logged.get("readers")
        if not isinstance(readers, list) or len(readers) != 2 \
                or not all(isinstance(r, Mapping) and r.get("proof") == "silent"
                           and r.get("spans") == [] for r in readers):
            raise ValueError(f"{sid}: logged line readers are not two silent readers")
        read_day = read_at.astimezone(UTC).date().isoformat()
        block_readers = [_silence_reader_from_line(r, str(prompt_sha)) for r in readers]
        silences.append({
            "source_id": sid,
            "url": url,
            "read_date": read_day,
            "sha256": str(page_sha),
            "text_sha256": str(text_sha),
            "agreement": line_hash(raw),
            "readers": block_readers,
        })
        sources_out.append({
            "source_id": sid,
            "snapshot_ref": f"sha256:{page_sha}",
            "retrieved_at": read_at.astimezone(UTC).replace(microsecond=0).isoformat(),
            "cited_regions": [r["id"] for r in row.get("cited_regions") or []] or ["page"],
        })
    primary = silences[0]
    block: dict[str, JsonValue] = {
        "rule": PROOF_RETAINED_RULE if all_retaining else PROOF_RULE,
        "decided_by": DECIDED_BY,
        "template": TEMPLATE_V2,
        "read_date": max(str(s["read_date"]) for s in silences),
        "sha256": primary["sha256"],
        "text_sha256": primary["text_sha256"],
        "url": primary["url"],
        "epoch": epoch,
        "agreement": primary["agreement"],
        "previous_value": previous,
        "previous_sources": list(previous_sources),
        "resolved_urls": [],
        "readers": primary["readers"],
        "silences": silences,
    }
    problem = words_problem(block, all_retaining)
    if problem is not None:
        raise ValueError(problem)
    return {
        "subject": subject,
        "facet": facet_id,
        "value": None,
        "state": "not_disclosed",
        "resolution": "cited",
        "source": sources_out[0],
        "sources": sources_out,
        "derivation": {"cited_change": block},
    }


def claims_proof(fact: Mapping[str, Any]) -> bool:
    """The fact's cited-change block claims a proof: its rule is a proof rule (``is_proof``) or
    its ``template`` is ``cited_reader.TEMPLATE_V2``. The build, the site loader and the held
    list take either only through ``proof_problem``; no block filed under template @1 names a
    template."""
    from decision.cited_reader import TEMPLATE_V2

    block = _block(fact)
    return block is not None and (is_proof(fact) or block.get("template") == TEMPLATE_V2)


#: A re-read epoch (``cited_change.fact_epoch`` of a fact that carries a cited-change block).
_REREAD = re.compile(r"reread:[0-9a-f]{64}")
#: A reader's keys on the block that its line does not hold, and its line's keys that the block
#: does not hold.
_BLOCK_ONLY = frozenset({"prompt_sha256", "manifest", "words"})
_LINE_ONLY = frozenset({"reason", "check"})


def _first(log: Any, digest: str) -> int | None:
    """The position of the first line of ``log`` whose ``line_hash`` is ``digest``."""
    from decision.quarantine_clearing import line_hash

    return next((n for n, raw in enumerate(log.lines) if line_hash(raw) == digest), None)


def _readers_problem(block: Mapping[str, Any], line: Mapping[str, Any], facet: str) -> str | None:
    """Why the block's readers are not the line's, in the line's order: each reader's id,
    family, version, value, reader value (kept or not), result, rule and spans (role, line,
    length, and ``sha256`` exactly where the line holds one) are its line entry's, its prompt
    hash is the line's, and both were shown one manifest of the line's URL and fact."""
    from decision.cited_reader import sha256

    readers, logged = block.get("readers"), line.get("readers")
    if not isinstance(readers, list) or not isinstance(logged, list) \
            or len(readers) != 2 or len(logged) != 2 \
            or not all(isinstance(r, Mapping) for r in (*readers, *logged)):
        return "the block's readers are not the line's two readers"
    for reader, entry in zip(readers, logged, strict=True):
        own = {k: v for k, v in reader.items() if k not in _BLOCK_ONLY}
        if own != {k: v for k, v in entry.items() if k not in _LINE_ONLY}:
            return "a reader on the block is not its reader on the line"
        if reader.get("prompt_sha256") != line.get("prompt_sha256"):
            return "a reader's prompt hash is not the line's"
    manifests = [reader.get("manifest") for reader in readers]
    hashes = manifests[0].get("input_sha256") if isinstance(manifests[0], Mapping) else None
    if manifests[0] != manifests[1] or not isinstance(hashes, Mapping) \
            or hashes.get("url") != sha256(str(line.get("url"))) \
            or hashes.get("facet") != sha256(facet):
        return "the readers were not shown one manifest of the line's page address and fact"
    return None


def _outcome_problem(fact: Mapping[str, Any], block: Mapping[str, Any], line: Mapping[str, Any],
                     index: int, log: Any, facet: str, cutoff: Any) -> str | None:
    """Why the fact is not what the line's outcome files: a ``filed`` line's agreed value, both
    readers proving it; a ``found_by_one`` line's one proved value with the confirmation the
    block names; or a ``silence`` line's not-disclosed state with no value. Each value is the
    line's exactly (``proof.value_key``)."""
    from decision.fact_state import has_value, is_state
    from decision.proof import value_key

    outcome, value, state = line.get("outcome"), fact.get("value"), fact.get("state")
    readers = line["readers"]
    proved = [r for r in readers if r.get("proof") == "proved"]
    if outcome in ("filed", "silence") and ("confirm" in block
                                            or "found_by_one_confirmed" in block):
        return f"a read whose outcome is {outcome!r} has no confirmation"
    if outcome == "silence":
        if line.get("agreed") is not True \
                or not all(r.get("proof") == "silent" for r in readers):
            return "the line is not an agreed silence"
        if value is not None or not is_state(state, "not_disclosed"):
            return "an agreed silence files only the not-disclosed state, with no value"
        return None
    if not has_value(state) or value is None:
        return "a proved value is filed only in a state that holds a value"
    want = value_key(value, facet)
    if outcome == "filed":
        if line.get("agreed") is not True or len(proved) != 2 \
                or value_key(line.get("agreed_value"), facet) != want \
                or any(value_key(r.get("value"), facet) != want for r in proved):
            return "the value is not the value both readers proved on the line"
        return None
    if outcome != "found_by_one":
        return f"a line whose outcome is {outcome!r} files nothing"
    if len(proved) != 1 or value_key(proved[0].get("value"), facet) != want:
        return "the value is not the value one reader proved on the line"
    return _confirmation_problem_at(block, line, index, log, cutoff)


def _confirmation_problem_at(block: Mapping[str, Any], line: Mapping[str, Any], index: int,
                             log: Any, cutoff: Any) -> str | None:
    """Why the block names no confirmation of the found-by-one ``line`` (at ``index`` in
    ``log``): the first confirmation line that names the line in ``read``, logged after it and
    within ``held_list.FILING_WINDOW`` of it, on or before ``cutoff``, of its subject, fact, page
    address, page and text hashes and epoch, by the reader that did not prove, saying yes."""
    from decision.cited_reader import CONFIRM_TEMPLATE
    from decision.held_list import FILING_WINDOW
    from decision.quarantine_clearing import _at, line_hash

    digest = block.get("confirm")
    if block.get("found_by_one_confirmed") is not True or not isinstance(digest, str):
        return "a found-by-one value is filed only with its confirmation"
    agreement = block["agreement"]
    first = next((n for n, entry in enumerate(log.entries)
                  if entry.get("template") == CONFIRM_TEMPLATE
                  and entry.get("read") == agreement), None)
    if first is None or line_hash(log.lines[first]) != digest:
        return "the confirmation is not the first confirmation line of the read"
    entry = log.entries[first]
    missed = next(r for r in line["readers"] if r.get("proof") != "proved")
    keys = ("subject", "facet", "url", "page_sha256", "text_sha256", "epoch")
    if entry.get("kind") != "confirm" or entry.get("states") is not True \
            or any(entry.get(k) != line.get(k) for k in keys) \
            or entry.get("confirmer") != {k: missed.get(k)
                                          for k in ("reader_id", "family", "version")}:
        return "the confirmation is not a yes to the read by the reader that did not prove"
    read_at, confirmed_at = _at(line.get("at")), _at(entry.get("at"))
    if first <= index or read_at is None or confirmed_at is None \
            or not read_at <= confirmed_at <= read_at + FILING_WINDOW:
        return "the confirmation is not logged after the read, within the filing window"
    if confirmed_at.astimezone(UTC).date() > cutoff:
        return "the confirmation is after this build's cutoff"
    return None


def _silence_readers_problem(readers: object, line: Mapping[str, Any]) -> str | None:
    """Why a multi-page silence entry's readers do not match its logged @2 silence line."""
    logged = line.get("readers")
    if not isinstance(readers, list) or not isinstance(logged, list) \
            or len(readers) != 2 or len(logged) != 2 \
            or not all(isinstance(r, Mapping) for r in (*readers, *logged)):
        return "the silence entry's readers are not the line's two readers"
    for reader, entry in zip(readers, logged, strict=True):
        if reader.get("proof") != "silent" or entry.get("proof") != "silent" \
                or reader.get("spans") != [] or entry.get("spans") != []:
            return "a silence entry's reader is not silent with empty spans"
        own = {k: v for k, v in reader.items() if k not in _BLOCK_ONLY}
        if own != {k: v for k, v in entry.items() if k not in _LINE_ONLY}:
            return "a silence entry's reader is not its reader on the line"
        if reader.get("prompt_sha256") != line.get("prompt_sha256"):
            return "a silence entry's reader prompt hash is not the line's"
    return None


def _next_url_read_at(log: Any, index: int, *, subject: str, facet: str,
                      epoch: str, url: str) -> datetime | None:
    """The timestamp of the next template @2 read of ``url`` for ``(subject, facet, epoch)``
    after ``index`` in ``log``, or ``None``."""
    from decision.cited_reader import TEMPLATE_V2
    from decision.quarantine_clearing import _at

    for entry in log.entries[index + 1:]:
        if (entry.get("subject"), entry.get("facet"), entry.get("epoch"), entry.get("url")) \
                == (subject, facet, epoch, url) and entry.get("template") == TEMPLATE_V2:
            at = _at(entry.get("at"))
            if at is not None:
                return at
    return None


def proof_problem(fact: Mapping[str, Any], subject: str, *, log: Any,
                  verdicts: Mapping[tuple[str, str, str], Any], sources: Mapping[str, str],
                  cutoff: date, ids: Sequence[str] = (),
                  refusals: Sequence[str],
                  source_kinds: Mapping[str, str] | None = None) -> str | None:
    """Why ``fact`` is not a proof the build serves as cited, or ``None``; the first that fails.

    ``log`` is the attempt log (``quarantine_clearing.AttemptLog``), ``verdicts`` the
    verification log ranked by the build's own rule, ``sources`` the source registry's URLs,
    ``cutoff`` the last day the caller may know, ``ids`` further identities the fact may carry
    in the verification log, ``refusals`` the raw lines of ``verification/cited-refusals.jsonl``
    (required so rejected-silence checks cannot be silently skipped), and ``source_kinds`` the
    optional source-registry kind map used to narrow ``other_source_unread`` to permitted kinds.
    Every date it judges is a logged line's ``at``, never today.

    1. The block is a proof block (``is_proof``) with ``template`` ``TEMPLATE_V2``, the fact
       carries no other ``derivation``, the rule is exactly ``PROOF_RETAINED_RULE`` on a page
       whose host lets us keep copies (``cited_change._classed_retaining`` true) and
       ``PROOF_RULE`` on any other, and ``words_problem`` finds nothing for that kind of page.
    2. No verdict holds the fact (``retained_correction.unresolved_holds``).
    3. ``agreement`` is the ``line_hash`` of a line of the log (its first occurrence) of this
       subject and fact, in the block's ``epoch``: a complete template @2 read made through the
       harness by two readers of distinct known families (``proof._counted``), with a zoned
       time; the epoch is ``epoch_root`` of the fact on the line's day, or a re-read epoch; and
       it reads under template @2 on that day (``template_for``).
    4. The fact is what the line's outcome files, its value exactly the line's
       (``proof.value_key``):
       ``filed``, the value both readers proved;
       ``found_by_one``, the value one proved, with the confirmation line ``confirm`` names (the
       read's first, logged after it within ``held_list.FILING_WINDOW`` and on or before
       ``cutoff``, of its page address, page and text hashes and epoch, by the reader that did
       not prove, saying yes); ``silence``, no value in the not-disclosed state.
    5. The block is the line's: its page and text hashes and page address, its ``decided_by``
       (the line's, or ``DECIDED_BY`` where the line holds none), each reader (by
       ``_readers_problem``), a region hash of the line that is a sha256; the fact cites exactly
       that copy (``snapshot_ref``) under the registered source of that address, retrieved on
       the line's day, which is the block's ``read_date``.
    6. Among the lines of the block's epoch and of the fact's own epoch
       (``cited_change.fact_epoch``) logged on or before ``cutoff``, every line names template
       @2 or the confirmation template, no stale line of either epoch names the agreement or
       the confirmation (``proof.stale_lines``), and no two proved values differ
       (``proof.conflict``).
    7. The line is on or before ``cutoff``, and no attempt of the fact in an epoch other than
       those two is logged after it.

    A fact or line this test cannot read fails it."""
    try:
        return _proof_problem(fact, subject, log=log, verdicts=verdicts, sources=sources,
                              cutoff=cutoff, ids=ids, refusals=refusals,
                              source_kinds=source_kinds)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "the fact or its logged lines cannot be read"


def _multi_silence_problem(fact: Mapping[str, Any], block: Mapping[str, Any], subject: str, *,
                           log: Any, verdicts: Mapping[tuple[str, str, str], Any],
                           sources: Mapping[str, str], cutoff: date, ids: Sequence[str],
                           refusals: Sequence[str],
                           source_kinds: Mapping[str, str] | None = None) -> str | None:
    """Validate a multi-page ``not_disclosed`` proof block (``block["silences"]``)."""
    from decision.cited_change import _classed_retaining, fact_epoch
    from decision.cited_reader import (
        CONFIRM_TEMPLATE,
        TEMPLATE_V2,
        epoch_root,
        template_for,
        upcoming_epoch_root,
    )
    from decision.fact_state import is_state
    from decision.proof import _counted, conflict, stale_lines
    from decision.quarantine_clearing import _at, line_hash
    from decision.registry import default
    from decision.retained_correction import unresolved_holds
    from decision.retention import cite_only_status

    if "confirm" in block or "found_by_one_confirmed" in block:
        return "a multi-page silence proof has no confirmation"
    if fact.get("value") is not None or not is_state(fact.get("state"), "not_disclosed"):
        return "a multi-page silence proof files only the not-disclosed state, with no value"
    silences = block.get("silences")
    if not isinstance(silences, list) or len(silences) < 2 \
            or not all(isinstance(s, Mapping) for s in silences):
        return "a multi-page silence proof requires at least two silent pages"
    urls = [s.get("url") for s in silences]
    if any(not isinstance(u, str) or cite_only_status(u) is None for u in urls):
        return "a silent page's host is unclassed or unreadable"
    all_retaining = all(_classed_retaining(u) is True for u in urls)
    if block.get("rule") != (PROOF_RETAINED_RULE if all_retaining else PROOF_RULE):
        return "the proof rule is not the rule of its pages"
    problem = words_problem(block, all_retaining)
    if problem is not None:
        return problem
    facet = fact.get("facet")
    if not isinstance(facet, str):
        return "the fact names no facet"
    try:
        held = unresolved_holds(fact, subject, verdicts=verdicts, log=log, ids=ids)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "the fact's verification record cannot be read"
    if held:
        return f"{len(held)} value(s) of the fact hold an unresolved verdict"
    epoch = block.get("epoch")
    if not isinstance(epoch, str) or not epoch:
        return "the block names no epoch"
    primary = silences[0]
    if (block.get("url"), block.get("sha256"), block.get("text_sha256"),
            block.get("agreement"), block.get("readers")) \
            != (primary.get("url"), primary.get("sha256"), primary.get("text_sha256"),
                primary.get("agreement"), primary.get("readers")):
        return "the block's primary fields do not match its first silence entry"
    refs = fact.get("sources")
    if not isinstance(refs, list):
        return "the fact must cite every silent page named in the proof block"
    silence_ids = {s.get("source_id") for s in silences if isinstance(s.get("source_id"), str)}
    silence_urls = {str(u) for u in urls}
    for ref in refs:
        rsid = ref.get("source_id") if isinstance(ref, Mapping) else None
        if isinstance(rsid, str) and rsid not in silence_ids \
                and sources.get(rsid) not in silence_urls:
            return f"other_source_unread: the fact cites {rsid}, which these silences did not cover"
    if len(refs) != len(silences):
        return "the fact must cite every silent page named in the proof block"
    permitted = set(default().facet(facet).permitted_source_kinds)
    for extra_sid in (*(fact.get("checked_sources") or ()),
                      *(block.get("previous_sources") or ())):
        if not isinstance(extra_sid, str) or not extra_sid \
                or extra_sid in silence_ids or sources.get(extra_sid) in silence_urls:
            continue
        if source_kinds is not None:
            if source_kinds.get(extra_sid) in permitted:
                return f"other_source_unread: the fact also cites {extra_sid}, " \
                    "which these silences did not cover"
        elif extra_sid in sources:
            return f"other_source_unread: the fact also cites {extra_sid}, " \
                "which these silences did not cover"

    seen_ids: set[str] = set()
    seen_urls: set[str] = set()
    seen_page_shas: set[str] = set()
    seen_text_shas: set[str] = set()
    agreements: list[str] = []
    indices: list[int] = []
    read_days: list[date] = []
    for item, ref in zip(silences, refs, strict=True):
        sid = item.get("source_id")
        url = item.get("url")
        page_sha = item.get("sha256")
        text_sha = item.get("text_sha256")
        if sid in seen_ids or url in seen_urls:
            return "a multi-page silence proof must name distinct sources and page addresses"
        if not isinstance(page_sha, str) or not isinstance(text_sha, str) \
                or page_sha in seen_page_shas or text_sha in seen_text_shas:
            return "a multi-page silence proof must name distinct page content"
        seen_ids.add(str(sid))
        seen_urls.add(str(url))
        seen_page_shas.add(page_sha)
        seen_text_shas.add(text_sha)
        agreement = str(item["agreement"])
        agreements.append(agreement)
        idx = _first(log, agreement)
        if idx is None:
            return "a silence agreement is not a line of the attempt log"
        indices.append(idx)
        line = log.entries[idx]
        if (line.get("subject"), line.get("facet"), line.get("epoch")) != (subject, facet, epoch):
            return "a silence agreement is not this fact's, in the epoch the block names"
        if not _counted(line) or line.get("outcome") != "silence" \
                or line.get("agreed") is not True:
            return "a silence agreement is not a complete @2 agreed silence"
        at = _at(line.get("at"))
        if at is None:
            return "a silence agreement has no zoned time"
        allowed_roots = {epoch_root(facet, line["at"])}
        upcoming = upcoming_epoch_root(facet, line["at"])
        if upcoming is not None:
            allowed_roots.add(upcoming)
        if epoch not in allowed_roots and not _REREAD.fullmatch(epoch):
            return "a silence agreement's epoch is not the fact's epoch on the line's day"
        if template_for(facet, epoch, [line], at=line["at"]) != TEMPLATE_V2:
            return "a silence agreement's epoch does not read under template @2 on the line's day"
        if (page_sha, text_sha, url) \
                != (line.get("page_sha256"), line.get("text_sha256"), line.get("url")):
            return "a silence entry's page is not its logged line's"
        if "decided_by" not in block \
                or block["decided_by"] != (line["decided_by"] if "decided_by" in line
                                           else DECIDED_BY):
            return "the block's decided_by is not the line's, or the record writer's"
        rprob = _silence_readers_problem(item.get("readers"), line)
        if rprob is not None:
            return rprob
        if not _hex(line.get("region_sha256")):
            return "a silence agreement holds no region hash"
        day = at.astimezone(UTC).date()
        read_days.append(day)
        retrieved = _at(ref.get("retrieved_at")) if isinstance(ref, Mapping) else None
        if not isinstance(ref, Mapping) or ref.get("source_id") != sid \
                or ref.get("snapshot_ref") != f"sha256:{line.get('page_sha256')}" \
                or sources.get(str(sid)) != url \
                or retrieved is None or retrieved.astimezone(UTC).date() != day \
                or item.get("read_date") != day.isoformat():
            return "each cited source must match its silent page read and day"
        next_at = _next_url_read_at(log, idx, subject=subject, facet=facet,
                                    epoch=epoch, url=str(url))
        ref_reason = silence_refusal_reason(refusals, subject=subject, facet=facet,
                                            epoch=epoch, source_id=str(sid),
                                            read_at=at, next_read_at=next_at,
                                            sources=sources, url=str(url))
        if ref_reason is not None:
            return f"a silent page was refused as {ref_reason}"
    if block.get("read_date") != max(read_days).isoformat():
        return "the block's read_date is not the latest silent page read day"
    if max(read_days) > cutoff:
        return "a silence agreement is after this build's cutoff"

    own = fact_epoch(fact)
    pairs = [(raw, entry) for raw, entry in zip(log.lines, log.entries, strict=True)
             if (entry.get("subject"), entry.get("facet")) == (subject, facet)
             and entry.get("epoch") in {epoch, own}]
    known = []
    for raw, entry in pairs:
        logged = _at(entry.get("at"))
        if logged is None or logged.astimezone(UTC).date() <= cutoff:
            known.append((raw, entry))
    if any(entry.get("template") not in (TEMPLATE_V2, CONFIRM_TEMPLATE) for _, entry in known):
        return "a template @1 line is in the fact's epoch"
    named_stale = stale_lines([entry for _, entry in known])
    if any(ag in named_stale for ag in agreements):
        return "a stale line names a silence agreement"
    try:
        named_conflict = conflict([e for _, e in known], facet, raws=[raw for raw, _ in known])
    except ValueError:
        return "the fact's epoch cannot be read"
    if named_conflict:
        return f"{len(named_conflict)} lines of the fact's epoch prove values that differ"
    for raw, entry in known:
        if line_hash(raw) in named_stale or not _counted(entry):
            continue
        if any(isinstance(r, Mapping) and r.get("proof") == "proved"
               for r in (entry.get("readers") or ())):
            return "a proved value is logged in the fact's epoch"
    last_index = max(indices)
    seen = {line_hash(raw) for raw in log.lines[:last_index + 1]}
    for raw, later in zip(log.lines[last_index + 1:], log.entries[last_index + 1:], strict=True):
        digest = line_hash(raw)
        if digest in seen:
            continue
        seen.add(digest)
        if (later.get("subject"), later.get("facet")) == (subject, facet) \
                and later.get("epoch") not in {epoch, own}:
            return "an attempt in another epoch was logged after the silence agreements"
    return None


def _proof_problem(fact: Mapping[str, Any], subject: str, *, log: Any,
                   verdicts: Mapping[tuple[str, str, str], Any], sources: Mapping[str, str],
                   cutoff: date, ids: Sequence[str], refusals: Sequence[str],
                   source_kinds: Mapping[str, str] | None = None) -> str | None:
    from decision.cited_change import _classed_retaining, fact_epoch
    from decision.cited_reader import (
        CONFIRM_TEMPLATE,
        TEMPLATE_V2,
        epoch_root,
        template_for,
        upcoming_epoch_root,
    )
    from decision.proof import _counted, conflict, stale_lines
    from decision.quarantine_clearing import _at, line_hash
    from decision.retained_correction import unresolved_holds

    if not isinstance(cutoff, date):
        return "no cutoff day is given"
    block = _block(fact)
    if block is None or not is_proof(fact) or block.get("template") != TEMPLATE_V2:
        return "the block is not a proof block of template @2"
    if set(fact["derivation"]) != {"cited_change"}:
        return "a proof carries no owner's ruling or other derivation"
    if "silences" in block:
        return _multi_silence_problem(fact, block, subject, log=log, verdicts=verdicts,
                                      sources=sources, cutoff=cutoff, ids=ids, refusals=refusals,
                                      source_kinds=source_kinds)
    retaining = _classed_retaining(block.get("url")) is True
    if block.get("rule") != (PROOF_RETAINED_RULE if retaining else PROOF_RULE):
        return "the proof rule is not the rule of its kind of page"
    problem = words_problem(block, retaining)
    if problem is not None:
        return problem
    facet = fact.get("facet")
    if not isinstance(facet, str):
        return "the fact names no facet"

    try:
        held = unresolved_holds(fact, subject, verdicts=verdicts, log=log, ids=ids)
    except (KeyError, TypeError, AttributeError, ValueError):
        return "the fact's verification record cannot be read"
    if held:
        return f"{len(held)} value(s) of the fact hold an unresolved verdict"

    epoch, agreement = block.get("epoch"), block.get("agreement")
    if not isinstance(epoch, str) or not isinstance(agreement, str):
        return "the block names no agreement and epoch"
    index = _first(log, agreement)
    if index is None:
        return "the agreement is not a line of the attempt log"
    line = log.entries[index]
    if (line.get("subject"), line.get("facet"), line.get("epoch")) != (subject, facet, epoch):
        return "the agreement is not this fact's, in the epoch the block names"
    if not _counted(line):
        return "the agreement is not a complete template @2 harness read by two distinct " \
            "known families"
    at = _at(line.get("at"))
    if at is None:
        return "the agreement has no zoned time"
    allowed_roots = {epoch_root(facet, line["at"])}
    upcoming = upcoming_epoch_root(facet, line["at"])
    if upcoming is not None:
        allowed_roots.add(upcoming)
    if epoch not in allowed_roots and not _REREAD.fullmatch(epoch):
        return "the agreement's epoch is not the fact's epoch on the line's day"
    if template_for(facet, epoch, [line], at=line["at"]) != TEMPLATE_V2:
        return "the agreement's epoch does not read under template @2 on the line's day"

    problem = _outcome_problem(fact, block, line, index, log, facet, cutoff)
    if problem is not None:
        return problem

    url, page = line.get("url"), line.get("page_sha256")
    if (block.get("sha256"), block.get("text_sha256"), block.get("url")) \
            != (page, line.get("text_sha256"), url) or not isinstance(url, str):
        return "the block's page is not the line's"
    if "decided_by" not in block \
            or block["decided_by"] != (line["decided_by"] if "decided_by" in line else DECIDED_BY):
        return "the block's decided_by is not the line's, or the record writer's"
    problem = _readers_problem(block, line, facet)
    if problem is not None:
        return problem
    if not _hex(line.get("region_sha256")):
        return "the agreement holds no region hash"
    day = at.astimezone(UTC).date()
    refs = fact.get("sources")
    ref = refs[0] if isinstance(refs, list) and len(refs) == 1 else None
    retrieved = _at(ref.get("retrieved_at")) if isinstance(ref, Mapping) else None
    if ref is None or ref.get("snapshot_ref") != f"sha256:{page}" \
            or sources.get(str(ref.get("source_id"))) != url \
            or retrieved is None or retrieved.astimezone(UTC).date() != day \
            or block.get("read_date") != day.isoformat():
        return "the fact cites the one page read, on the day the agreement was logged"
    if line.get("outcome") == "silence":
        next_at = _next_url_read_at(log, index, subject=subject, facet=facet,
                                    epoch=epoch, url=url)
        ref_reason = silence_refusal_reason(refusals, subject=subject, facet=facet,
                                            epoch=epoch, source_id=str(ref.get("source_id")),
                                            read_at=at, next_read_at=next_at,
                                            sources=sources, url=url)
        if ref_reason is not None:
            return f"the silent page was refused as {ref_reason}"

    own = fact_epoch(fact)
    pairs = [(raw, entry) for raw, entry in zip(log.lines, log.entries, strict=True)
             if (entry.get("subject"), entry.get("facet")) == (subject, facet)
             and entry.get("epoch") in {epoch, own}]
    known = []
    for raw, entry in pairs:
        logged = _at(entry.get("at"))
        if logged is None or logged.astimezone(UTC).date() <= cutoff:
            known.append((raw, entry))
    if any(entry.get("template") not in (TEMPLATE_V2, CONFIRM_TEMPLATE) for _, entry in known):
        return "a template @1 line is in the fact's epoch"
    # A read whose quote has left its page (``proof.STALE_KIND``) proves nothing now, so the
    # value it filed is not served, whether or not a later read stands.
    named = stale_lines([entry for _, entry in known])
    if agreement in named or block.get("confirm") in named:
        return "a stale line names the agreement or its confirmation"
    try:
        named = conflict([e for _, e in known], facet, raws=[raw for raw, _ in known])
    except ValueError:
        return "the fact's epoch cannot be read"
    if named:
        return f"{len(named)} lines of the fact's epoch prove values that differ"

    if day > cutoff:
        return "the agreement is after this build's cutoff"
    seen = {line_hash(raw) for raw in log.lines[:index + 1]}
    for raw, later in zip(log.lines[index + 1:], log.entries[index + 1:], strict=True):
        digest = line_hash(raw)
        if digest in seen:
            continue
        seen.add(digest)
        if (later.get("subject"), later.get("facet")) == (subject, facet) \
                and later.get("epoch") not in {epoch, own}:
            return "an attempt in another epoch was logged after the agreement"
    return None
