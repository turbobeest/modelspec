"""The owner's ruling past a recorded rule-15 disagreement (MODEL-551).

Rule 15 (``decision.cited_change``) changes a value on a cite-only page only when two
readers of different families agree. A complete attempt whose readers disagreed blocks
that subject, facet and epoch for good (``prior_attempt_disagreed``): no retry can shop
for agreement. Such a fact needs the owner's ruling, and this module is the only place a
ruling is accepted.

A ruling is one line of the append-only ``verification/owner-rulings.jsonl`` in the data
directory, with exactly ``FIELDS``:

* ``subject``, ``facet``, ``epoch``: the attempt-log key it rules on;
* ``value``, ``state``: what the fact becomes (``known`` with a value of the facet's type,
  or ``not_disclosed`` with none);
* ``ruled_by`` (one of ``OWNERS``, a list in code), ``ruled_at`` (a day), ``ticket``;
* ``source_ids``: the registered cite-only sources the disagreeing readers read, and any
  other registered cite-only source the fact cites (MODEL-491);
* ``resolves``: the ``attempt_id`` of each disagreeing attempt it settles (for a template @2
  conflict, the ``quarantine_clearing.line_hash`` of each of its lines);
* ``basis``: short, counts and field names only, never page text.

``ruling_problem`` checks a line against the attempt log and the source registry: an owner,
a ticket, a day no earlier than the attempts it resolves, a value of the facet's type, and
for each resolved id an attempt for exactly that subject, facet and epoch that the gate itself
counts as a disagreement (``blocks_rule_15``, the one test both use: a harness or a seeded
attempt), with a zoned time and a page hash that pin the copy it read. Every source is
registered on a cite-only host; every page a resolved attempt read is one of them, and any
other is a source the fact cited before the ruling (its earlier claim), at that claim's copy.

A ruling on a page whose host retains copies (MODEL-607, orchestrator 2026-12-04, J11) carries
one more field, ``section`` (``SECTION_FIELDS``): the part of the retained copy the ruled value
is read from, by the copy's hash (``page_sha256``, the copy the latest resolved attempt read),
its byte range (``start``, ``end``), the section's own hash (``sha256``) and its ``text``, which
a retaining host lets us keep. It is checked by ``section_problem``: every source is on a host
that retains copies; the ruling is of a known value, never an absence (an absence goes through
the absence correction, ``decision.retained_correction``); each resolved attempt is a split of
the ruled epoch in which a reader of the split stated the ruled value (a ruling
never contradicts both readers, and an answer a reader did not give is no reading); and the
ruled value appears verbatim in the section's text (``value_in_text``). The filer
(``scripts/file_owner_ruling.py``) cuts the section from the copy itself and checks the copy's
hash; a ruling on a cite-only page carries no section (no page text is kept for it).

A ruling on a template @2 conflict (MODEL-646, ``decision.proof.is_v2``) resolves the
``quarantine_clearing.line_hash`` of each line of the conflict, never its ``attempt_id``: exactly
the lines ``decision.proof.conflict`` names among the lines of the ruling's epoch and, for a
re-read epoch, the epoch of the read a proof block in it rests on (``proof_scope``: for a fact
whose proof block rests on that read, the epochs the gate entry counts a conflict in). A template
@2 line whose text in the log is not as the gate writes it is named by no id (``Logged``). A
line a stale line names is in no conflict, so it is never resolved.
The ruled value is one a reader proved on a resolved line, by ``decision.proof.value_key``. On a
retaining page the section holds, folded, the quote of a reader that proved the ruled value, by
its span's length and hash, in the section's own page lines. The filer drops the fact's proof
block; the ruling's epoch stands only on a ruling line of the log that resolves template @2
lines (``ruled_epoch``).

A ruled fact carries the line as ``derivation.owner_ruling`` and cites each source at the
copy its resolved attempt read (``snapshot_ref``, ``retrieved_at``), or, for a source no
resolved attempt read, at the copy the fact's claim before the ruling names
(``ruling_copies``). ``admits`` is the build's test (``decision.snapshot``): the fact's
location, value, state and sources must be the ruling's, and the ruling valid, or the fact
is not admitted. Outwardly a ruled fact is an admitted cited fact: ``verification`` null and
the existing ``citation`` object; the ruling block is internal and never served. Nothing here
lifts a quarantine (that is the owner's open question), and nothing here writes:
``scripts/file_owner_ruling.py`` does.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, date, datetime
from pathlib import Path
from typing import Any

from decision.fact_state import has_value, is_state

#: Who may rule. A ruling by anyone else is refused, by the filer and by the build.
OWNERS = frozenset({"jamie"})
RULINGS_FILE = "verification/owner-rulings.jsonl"
RULE = "owner-ruling@1"
#: The collector that files a ruling's claim (``scripts/file_owner_ruling.py``).
AGENT = "owner-ruling"
#: Exactly the fields of a ruling line.
FIELDS = ("subject", "facet", "epoch", "value", "state", "ruled_by", "ruled_at", "ticket",
          "source_ids", "resolves", "basis")
STATES = frozenset({"known", "not_disclosed"})
#: The one optional field: a ruling on a page whose host retains copies (MODEL-607).
SECTION = "section"
SECTION_FIELDS = ("page_sha256", "start", "end", "sha256", "text")
#: The longest section a ruling may keep, in bytes of UTF-8.
MAX_SECTION_BYTES = 2000
MAX_BASIS = 400
_TICKET = re.compile(r"MODEL-[1-9][0-9]*")
_ATTEMPT = re.compile(r"sha256:[0-9a-f]{64}")
_HEX = re.compile(r"[0-9a-f]{64}")


def attempt_id(entry: Mapping[str, Any]) -> str:
    """A logged attempt's id: the sha256 of its canonical JSON. The attempt log has no ids,
    and a line is never rewritten, so its content names it."""
    text = json.dumps(entry, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return "sha256:" + hashlib.sha256(text.encode("utf-8")).hexdigest()


def _canonical(value: Any, facet_id: str) -> str:
    from decision.cited_reader import canonical

    return canonical(value, facet_id)


def _exact(value: Any) -> str:
    """A value in one exact spelling: keys sorted, types kept (``30`` is not ``30.0``, ``1``
    is not ``true``), no rounding and no reordering."""
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))


def split_status(entry: Any, facet_id: str) -> str | None:
    """The one rule-15 split test (MODEL-491), for the fact gate, the filer and the build.

    ``None``: the line does not block (not complete, or agreed). ``"split"``: a well-formed
    disagreement the owner may rule past: ``complete`` is ``True`` and ``agreed`` is ``False``
    (booleans), exactly two readers with id, family and version of two distinct known lineages
    (the gate's own ``_check_identities``) whose values the gate's comparison tells apart, a page
    hash and a zoned read time, and the provenance its writer records: a harness attempt's prompt
    hash and the gate's own fetch (``own_fetch``, required since ``OWN_FETCH_SINCE``;
    ``decision.cited_reader.read_page``), or a seeded line marked ``seeded`` with ``harness``
    false. ``"malformed"``: any other line that looks complete and not agreed. The
    gate fails closed and blocks on it as on a split, but no ruling can resolve it.

    A template @2 line (``decision.proof.is_v2``) is ``"split"`` only when it is a conflict
    the harness wrote (``_proof_split``), and ``None`` otherwise."""
    from types import SimpleNamespace

    from decision.cited_change import _check_identities
    from decision.proof import is_v2

    if is_v2(entry):
        return "split" if _proof_split(entry, facet_id) else None
    if not isinstance(entry, Mapping) or not entry.get("complete") or entry.get("agreed"):
        return None
    readers = entry.get("readers")
    if not (entry.get("complete") is True and entry.get("agreed") is False
            and isinstance(readers, list) and len(readers) == 2
            and all(isinstance(r, Mapping) and "value" in r for r in readers)
            and _HEX.fullmatch(str(entry.get("page_sha256") or ""))
            and _at(entry) is not None):
        return "malformed"
    harness, seeded = entry.get("harness"), entry.get("seeded")
    if not ((harness is True and seeded is not True
             and _HEX.fullmatch(str(entry.get("prompt_sha256") or ""))
             and _gate_fetched(entry))
            or (harness is False and seeded is True)):
        return "malformed"
    pair = [SimpleNamespace(**{k: r.get(k) for k in ("reader_id", "family", "version")})
            for r in readers]
    first, second = (_canonical(r["value"], facet_id) for r in readers)
    if _check_identities(pair) is not None or first == second:
        return "malformed"
    return "split"


#: When the harness began recording ``own_fetch`` (MODEL-573, engine main 2026-11-27T02:30:03Z).
#: A harness attempt logged since must carry it to be ruled on: a ruling never rests on page
#: bytes or a transport a caller supplied. An attempt logged before cannot carry it and keeps
#: the earlier rule (its prompt and page hashes).
OWN_FETCH_SINCE = datetime(2026, 11, 27, 2, 30, 3, tzinfo=UTC)


def _gate_fetched(entry: Mapping[str, Any]) -> bool:
    at = _at(entry)
    return at is not None and (entry.get("own_fetch") is True or at < OWN_FETCH_SINCE)


def _proof_split(entry: Mapping[str, Any], facet_id: str) -> bool:
    """A template @2 conflict the owner may rule past: ``outcome`` ``conflict``, ``complete``
    true, written by the harness and not seeded, with its prompt, page and text hashes, a zoned
    read time and the gate's own fetch (``own_fetch`` true), and exactly two readers of two
    distinct known lineages (``_check_identities``), both ``proved``, whose values differ by
    ``decision.proof.value_key``, the key every comparison of two @2 values reads."""
    from types import SimpleNamespace

    from decision.cited_change import _check_identities
    from decision.proof import value_key

    readers = entry.get("readers")
    if not (entry.get("outcome") == "conflict" and entry.get("complete") is True
            and entry.get("harness") is True and entry.get("seeded") is not True
            and all(_HEX.fullmatch(str(entry.get(k) or ""))
                    for k in ("prompt_sha256", "page_sha256", "text_sha256"))
            and _at(entry) is not None and entry.get("own_fetch") is True
            and isinstance(readers, list) and len(readers) == 2
            and all(isinstance(r, Mapping) and r.get("proof") == "proved" and "value" in r
                    for r in readers)):
        return False
    pair = [SimpleNamespace(**{k: r.get(k) for k in ("reader_id", "family", "version")})
            for r in readers]
    return _check_identities(pair) is None \
        and value_key(readers[0]["value"], facet_id) != value_key(readers[1]["value"], facet_id)


def blocks_rule_15(entry: Any) -> bool:
    """Whether the gate refuses on ``entry`` (``prior_attempt_disagreed``): a split or a malformed
    look-alike (``split_status``; the gate fails closed). The facet is not needed to block. A
    template @2 line (``decision.proof.is_v2``) blocks only when its ``outcome`` is
    ``conflict``."""
    from decision.proof import is_v2

    if is_v2(entry):
        return entry.get("outcome") == "conflict"
    return isinstance(entry, Mapping) and bool(entry.get("complete")) and not entry.get("agreed")


def legacy_split_ids(root: str | Path) -> frozenset[str]:
    """The ``attempt_id`` of each line of the attempt log's pinned legacy prefix in the data
    checkout ``root`` (``read_lines(...).legacy``, from the log's raw bytes): the untagged splits
    a ruling may rest on, for the build, the filer and the owner-rulings check alike (MODEL-491).
    Never read from an environment variable: always from the root whose log is checked."""
    from decision.cited_reader import ATTEMPTS_FILE

    return read_lines(Path(root) / ATTEMPTS_FILE).legacy


def is_split(entry: Any, facet_id: str, *, legacy: Collection[str] = frozenset()) -> bool:
    """A split the owner may rule past: ``split_status`` is ``"split"``, and the gate tagged the
    line ``split`` under its hash, or the line is one of the attempt log's pinned legacy prefix
    (``legacy``: their ``attempt_id``s, ``hold_evidence.legacy_ids``), logged before the gate
    wrote the tag (MODEL-491). An untagged split appended after the prefix is no split here."""
    if split_status(entry, facet_id) != "split":
        return False
    return entry.get("kind") == "split" or attempt_id(entry) in legacy


def disagreed(entry: Mapping[str, Any], facet_id: str) -> bool:
    """A real rule-15 ``readers_disagree``: a complete attempt made through the harness (a
    prompt hash and a page hash recorded), whose two readers pass the gate's own identity
    check (``decision.cited_change._check_identities``: id, family and version, two distinct
    known lineages) and returned values the gate's comparison tells apart. A seeded attempt,
    a reader with no identity or two readers of one family is not one."""
    from types import SimpleNamespace

    from decision.cited_change import _check_identities

    readers = entry.get("readers")
    if not (entry.get("complete") is True and entry.get("agreed") is False
            and entry.get("harness") is True
            and _HEX.fullmatch(str(entry.get("prompt_sha256") or ""))
            and _HEX.fullmatch(str(entry.get("page_sha256") or ""))
            and isinstance(readers, list) and len(readers) == 2
            and all(isinstance(r, Mapping) and "value" in r for r in readers)):
        return False
    pair = [SimpleNamespace(**{k: r.get(k) for k in ("reader_id", "family", "version")})
            for r in readers]
    return _check_identities(pair) is None and _canonical(readers[0]["value"], facet_id) \
        != _canonical(readers[1]["value"], facet_id)


class RepeatedKeyError(ValueError):
    """A JSON object repeats a key once decoded. The message names a line, never a key."""


def _unique_keys(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    """A JSON object whose keys are unique once decoded: ``"a"`` and its escaped spelling
    are one key."""
    out: dict[str, Any] = {}
    for key, value in pairs:
        if key in out:
            raise RepeatedKeyError("a JSON object repeats a key")
        out[key] = value
    return out


def loads(line: str) -> Any:
    """``json.loads`` that refuses a repeated key at any depth, in any spelling."""
    return json.loads(line, object_pairs_hook=_unique_keys)


def read_json_lines(path: Path) -> list[Any]:
    """Every non-blank line of a JSON-lines file, decoded by ``loads``; an absent file is
    empty. The build reads ``verification/log.jsonl`` through this (MODEL-554): a row that
    repeats ``outcome`` would otherwise read as its last spelling. Raises ``RepeatedKeyError``
    naming the file, the first line and how many lines repeat a key; other decoding errors as
    ``json.loads`` raises them."""
    if not path.is_file():
        return []
    return _json_lines(path.read_text(encoding="utf-8"), path)


def read_json_log(legacy: Path) -> list[Any]:
    """``read_json_lines`` over a rotated log (MODEL-599): the legacy file, then its monthly
    segments in name order (``decision.log_segments``), each decoded by ``loads``; an error
    names the file and line it is in. An absent log is empty."""
    from decision.log_segments import log_files

    out: list[Any] = []
    for path in log_files(legacy):
        out.extend(_json_lines(path.read_text(encoding="utf-8"), path))
    return out


def _json_lines(text: str, path: Path) -> list[Any]:
    out, repeated = [], []
    for number, line in enumerate(text.splitlines(), 1):
        if not line.strip():
            continue
        try:
            out.append(loads(line))
        except RepeatedKeyError:
            repeated.append(number)
    if repeated:
        raise RepeatedKeyError(f"{path}: line {repeated[0]}: a JSON object repeats a key "
                               f"({len(repeated)} line(s) repeat a key)")
    return out


class Logged(dict):
    """An attempt line as parsed, with ``raw``: its exact text in the log, as ``read_lines`` of
    the attempt log and ``logged_lines`` read it. A template @2 line or a confirmation line whose
    ``raw`` is not the text the gate writes for it is named by no id (``_written_id``)."""

    raw: str | None = None


def logged_lines(text: str) -> list[Any]:
    """Each non-blank line of ``text`` decoded by ``loads``; a JSON object as a ``Logged`` that
    keeps its exact text."""
    out: list[Any] = []
    for line in text.splitlines():
        if line.strip():
            out.append(_logged(loads(line), line))
    return out


def _logged(obj: Any, raw: str) -> Any:
    if not isinstance(obj, dict):
        return obj
    entry = Logged(obj)
    entry.raw = raw
    return entry


class Lines(list):
    """``read_lines``' objects, with ``legacy``: the ``attempt_id`` of each line of the attempt
    log's pinned legacy prefix when the file is that log, read from the very bytes the lines were
    parsed from (MODEL-491); empty for any other file."""

    legacy: frozenset[str] = frozenset()


def read_lines(path: Path) -> Lines:
    """Every line of a JSON-lines file as an object; an absent file is empty. Raises
    ``ValueError`` on a line that is not a JSON object or repeats a key. For the attempt log
    (``cited_reader.ATTEMPTS_FILE``), ``legacy`` carries its legacy split ids, from the same
    read of its raw bytes, so a check never takes them from another checkout. Each line, of any
    file and however its path is spelled, is a ``Logged`` that keeps its exact text."""
    from decision.cited_reader import ATTEMPTS_FILE
    from decision.hold_evidence import legacy_ids, legacy_lines

    path = Path(path)
    if not path.is_file():
        return Lines()
    data = path.read_bytes()
    text = data.decode("utf-8")
    out = Lines(_json_lines(text, path))
    if not all(isinstance(obj, dict) for obj in out):
        raise ValueError("a line is not a JSON object")
    # Each line keeps its exact text, however the path is spelled (MODEL-646).
    raws = [line for line in text.splitlines() if line.strip()]
    out[:] = [_logged(obj, raw) for obj, raw in zip(out, raws, strict=True)]
    if path.as_posix().endswith("/" + ATTEMPTS_FILE):
        out.legacy = legacy_ids(legacy_lines(ATTEMPTS_FILE, data))
    return out


def ruling_block(fact: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The ``owner_ruling`` block of a fact (in its ``derivation``), or ``None``."""
    derivation = fact.get("derivation") if isinstance(fact, Mapping) else None
    block = derivation.get("owner_ruling") if isinstance(derivation, Mapping) else None
    return block if isinstance(block, Mapping) else None


def fact_epoch(fact: Mapping[str, Any]) -> str:
    """The fact's epoch by rule 15's own function (``decision.cited_change.fact_epoch``),
    never by its ruling block: a block cannot choose the epoch it is checked in. A ruled fact
    keeps the cited-change block it had, so a ruling in a re-read epoch stays in it."""
    from decision.cited_change import fact_epoch as rule_15_epoch

    return rule_15_epoch(fact)


#: A ruled fact's page that changed reopens rule 15 in ``<ruled epoch>:reopen:<region hash>``
#: (MODEL-562, ``decision.ruling_reread``); the owner may rule again in such an epoch.
REOPEN_MARK = ":reopen:"
_REOPENED = re.compile(rf"(?:{re.escape(REOPEN_MARK)}[0-9a-f]{{64}})+")


_REREAD_EPOCH = re.compile(r"reread:[0-9a-f]{64}")


def _ruled_base(fact: Mapping[str, Any], subject: str | None,
                rulings: Sequence[Mapping[str, Any]] | None,
                attempts: Sequence[Mapping[str, Any]] | None) -> str:
    """The epoch a ruled fact's ruling extends: rule 15's (``fact_epoch``), or, for a fact that
    carries no cited-change block, the re-read epoch ``reread:<hash>`` its ruling block names
    (alone or reopened) when ``rulings`` (the owner-ruling log) holds a line for ``subject``, the
    fact's facet and that epoch, and every id the line resolves names a template @2 line of
    ``attempts`` (``resolve_id``). A ruling on a template @2 conflict of a proved fact is filed in
    its re-read epoch and its proof block dropped (MODEL-646); the log, never the card, names
    that epoch. A ruling on template @1 lines keeps rule 15's."""
    from decision.cited_change import cited_change_block
    from decision.proof import is_v2

    base = fact_epoch(fact)
    block = ruling_block(fact)
    epoch = block.get("epoch") if block is not None else None
    if subject is None or rulings is None or attempts is None or not isinstance(epoch, str) \
            or cited_change_block(fact) is not None:
        return base
    found = _REREAD_EPOCH.match(epoch)
    if found is None:
        return base
    named, rest = found.group(0), epoch[found.end():]
    if rest and not _REOPENED.fullmatch(rest):
        return base
    key = (subject, fact.get("facet"), named)
    for line in rulings:
        if not isinstance(line, Mapping) \
                or (line.get("subject"), line.get("facet"), line.get("epoch")) != key:
            continue
        resolves = line.get("resolves")
        lines = resolved_attempts(line, attempts)
        if isinstance(resolves, list) and resolves and len(lines) == len(set(resolves)) \
                and all(is_v2(entry) for entry in lines.values()):
            return named
    return base


def ruled_epoch(fact: Mapping[str, Any], *, subject: str | None = None,
                rulings: Sequence[Mapping[str, Any]] | None = None,
                attempts: Sequence[Mapping[str, Any]] | None = None) -> str:
    """The epoch a ruled fact's ruling is checked in: rule 15's (``fact_epoch``), or a reopened
    epoch that extends it (``<fact_epoch>:reopen:<hash>``, repeated), when the ruling block names
    one. A block cannot name any other epoch: one that does is checked in rule 15's, where its
    ruling line is not. Only the gate reads in a reopened epoch, and only once the rolling
    re-read recorded it, so a disagreement logged there is one the gate made.

    Given ``subject``, ``rulings`` (the owner-ruling log) and ``attempts`` (the attempt log), a
    fact with no cited-change block whose ruling block names a re-read epoch is checked in it, or
    in a reopened epoch that extends it, only when the log holds a ruling on template @2 lines
    for that subject, facet and re-read epoch (``_ruled_base``)."""
    base = _ruled_base(fact, subject, rulings, attempts)
    block = ruling_block(fact)
    epoch = block.get("epoch") if block is not None else None
    if isinstance(epoch, str) and epoch.startswith(base) \
            and _REOPENED.fullmatch(epoch[len(base):]):
        return epoch
    return base


def cited_change_logged(fact: Mapping[str, Any], subject: str,
                        attempts: Sequence[Mapping[str, Any]]) -> bool:
    """Whether the fact's cited-change block (which names its re-read epoch) is one the gate
    made: a complete agreed harness attempt for this subject and facet read the page the block
    records (``page_sha256`` equals its ``sha256``, and the logged ``text_sha256``, the hash
    the epoch is named by, equals its ``text_sha256``) with the prompt each recorded reader
    was sent. Every field the epoch is made of is bound to the attempt log; an attempt logged
    before the log kept the text hash binds a block only when the block names its epoch by the
    page hash. A fact with no such block is in ``initial`` and passes. A fabricated block
    cannot choose the epoch a ruling is checked in.

    A proof block (``proof_record.claims_proof``) is bound to its lines as
    ``proof_record.proof_problem`` binds it (``_proof_logged``): its agreement, and the
    confirmation it names, are logged lines of this subject and fact, in its epoch, of its page
    address and its page and text hashes."""
    from decision.cited_change import cited_change_block
    from decision.proof_record import claims_proof

    block = cited_change_block(fact)
    if block is None:
        return True
    if claims_proof(fact):
        return _proof_logged(block, subject, fact.get("facet"), attempts)
    readers = block.get("readers")
    if not isinstance(readers, list) or not readers \
            or not all(isinstance(r, Mapping) for r in readers):
        return False
    prompts = {r.get("prompt_sha256") for r in readers}
    return any(
        (a.get("subject"), a.get("facet")) == (subject, fact.get("facet"))
        and a.get("complete") is True and a.get("agreed") is True and a.get("harness") is True
        and _HEX.fullmatch(str(a.get("page_sha256") or ""))
        and a.get("page_sha256") == block.get("sha256") and prompts == {a.get("prompt_sha256")}
        and a.get("text_sha256") == block.get("text_sha256")
        for a in attempts)


def _written_id(entry: Mapping[str, Any]) -> str | None:
    """The ``quarantine_clearing.line_hash`` of an attempt line as ``read_page_v2`` and
    ``confirm_quote`` write it (``quarantine_clearing._written``). A line logged in another
    spelling has another hash, so nothing names it by this one; a ``Logged`` line whose exact
    text is not that spelling has no id (``None``): no ruling resolves it, no proof block rests
    on it."""
    from decision.quarantine_clearing import _written, line_hash

    written = _written(entry)
    raw = getattr(entry, "raw", None)
    if raw is not None and raw != written:
        return None
    return line_hash(written)


def _says_yes(check: Any, line: Mapping[str, Any], line_id: Any, subject: str,
              facet: Any) -> bool:
    """``check`` is a confirmation line that says yes to the found-by-one read ``line`` (whose id
    is ``line_id``): of the confirmation template, ``kind`` ``confirm``, ``states`` true, naming
    that read, by its one reader that did not prove, of this subject and fact and of the read's
    page address, page and text hashes and epoch."""
    from decision.cited_reader import CONFIRM_TEMPLATE

    keys = ("url", "page_sha256", "text_sha256", "epoch")
    missed = [r for r in line.get("readers") or ()
              if isinstance(r, Mapping) and r.get("proof") != "proved"]
    return isinstance(check, Mapping) and check.get("template") == CONFIRM_TEMPLATE \
        and check.get("kind") == "confirm" and check.get("states") is True \
        and check.get("read") == line_id and len(missed) == 1 \
        and (check.get("subject"), check.get("facet")) == (subject, facet) \
        and all(check.get(k) == line.get(k) for k in keys) \
        and check.get("confirmer") == {k: missed[0].get(k)
                                       for k in ("reader_id", "family", "version")}


def _proof_logged(block: Mapping[str, Any], subject: str, facet: Any,
                  attempts: Sequence[Mapping[str, Any]]) -> bool:
    """The proof block's ``agreement`` is the line hash of a complete template @2 harness read
    by two distinct known families (``proof._counted``) of this subject and fact, in the block's
    ``epoch``, at its page address and with its page and text hashes, whose outcome files a value
    or an agreed silence, read with the prompt each recorded reader was sent; a found-by-one read
    only with the confirmation the block names (``confirm``, ``found_by_one_confirmed``): a line
    of the confirmation template that names that read, by the reader that did not prove, saying
    yes, of the same page and epoch. Any other block is not logged."""
    from decision.cited_reader import CONFIRM_TEMPLATE
    from decision.proof import _counted, is_v2

    by_id: dict[str, Mapping[str, Any]] = {}
    for entry in attempts:
        if isinstance(entry, Mapping) and (is_v2(entry)
                                           or entry.get("template") == CONFIRM_TEMPLATE):
            digest = _written_id(entry)
            if digest is not None:
                by_id.setdefault(digest, entry)
    line = by_id.get(str(block.get("agreement")))
    readers = block.get("readers")
    if line is None or not _counted(line) or not isinstance(readers, list) or not readers \
            or not all(isinstance(r, Mapping) for r in readers):
        return False
    if (line.get("subject"), line.get("facet")) != (subject, facet) \
            or (line.get("url"), line.get("page_sha256"), line.get("text_sha256"),
                line.get("epoch")) \
            != (block.get("url"), block.get("sha256"), block.get("text_sha256"),
                block.get("epoch")) \
            or {r.get("prompt_sha256") for r in readers} != {line.get("prompt_sha256")}:
        return False
    outcome = line.get("outcome")
    confirmed = "confirm" in block or "found_by_one_confirmed" in block
    if outcome == "silence" and "silences" in block:
        if confirmed:
            return False
        silences = block.get("silences")
        if not isinstance(silences, list) or len(silences) < 2:
            return False
        first = silences[0]
        if not isinstance(first, Mapping) or (
            block.get("url"), block.get("sha256"), block.get("text_sha256"), block.get("agreement")
        ) != (
            first.get("url"), first.get("sha256"), first.get("text_sha256"), first.get("agreement")
        ):
            return False
        seen_urls: set[str] = set()
        seen_agreements: set[str] = set()
        seen_shas: set[str] = set()
        seen_text_shas: set[str] = set()
        for item in silences:
            if not isinstance(item, Mapping):
                return False
            ag = item.get("agreement")
            url = item.get("url")
            sha = item.get("sha256")
            tsha = item.get("text_sha256")
            if not all(isinstance(v, str) and v for v in (ag, url, sha, tsha)):
                return False
            if (url in seen_urls or ag in seen_agreements
                    or sha in seen_shas or tsha in seen_text_shas):
                return False
            seen_urls.add(url)
            seen_agreements.add(ag)
            seen_shas.add(sha)
            seen_text_shas.add(tsha)
            sline = by_id.get(ag)
            sreaders = item.get("readers")
            if sline is None or not _counted(sline) or sline.get("outcome") != "silence" \
                    or sline.get("agreed") is not True \
                    or not isinstance(sreaders, list) or not sreaders \
                    or not all(isinstance(r, Mapping) for r in sreaders):
                return False
            if (sline.get("subject"), sline.get("facet")) != (subject, facet) \
                    or (sline.get("url"), sline.get("page_sha256"), sline.get("text_sha256"),
                        sline.get("epoch")) \
                    != (url, sha, tsha, block.get("epoch")) \
                    or {r.get("prompt_sha256") for r in sreaders} != {sline.get("prompt_sha256")}:
                return False
        return True
    if outcome in ("filed", "silence"):
        return not confirmed
    if outcome != "found_by_one" or block.get("found_by_one_confirmed") is not True:
        return False
    return _says_yes(by_id.get(str(block.get("confirm"))), line, block.get("agreement"),
                     subject, facet)


def ruling_claim_events(events_path: Path) -> tuple[dict[str, dict[str, Any]],
                                                     dict[str, tuple[dict[str, Any], ...]]]:
    """``(claims, history)`` for each fact whose latest filed claim (the latest ``collected``
    event in the queue, ordered as ``decision.verify.Queue``: by time, no zone means UTC, a
    later line on a tie) was filed by the owner-ruling filer. ``claims`` maps the fact id to
    that claim; ``history`` to every ``collected`` and ``checked`` event for the fact, in queue
    order, so a build as of an earlier day can find the claim that stood then. Any later
    admitted change files a later claim, so a fact absent here has no standing ruling."""
    from decision.log_segments import iter_lines

    events: dict[str, list[tuple[datetime, int, dict[str, Any]]]] = {}
    # The legacy file, then the monthly segments in name order (MODEL-599).
    for index, line in enumerate(iter_lines(events_path)):
        if '"collected"' not in line and '"checked"' not in line:
            continue
        event = json.loads(line)
        kind = event.get("event")
        target = ((event.get("claim") or {}).get("target") if kind == "collected"
                  else event.get("target") if kind == "checked" else None)
        if isinstance(target, dict) and target.get("kind") == "fact" and target.get("id"):
            events.setdefault(target["id"], []).append((_event_time(event), index, event))
    claims, history = {}, {}
    for fid, rows in events.items():
        ordered = [event for _, _, event in sorted(rows, key=lambda r: (r[0], r[1]))]
        collected = [e for e in ordered if e.get("event") == "collected"]
        if collected and (collected[-1]["claim"].get("collector") or {}).get("agent") == AGENT:
            claims[fid] = collected[-1]["claim"]
            history[fid] = tuple(ordered)
    return claims, history


def latest_ruling_claims(events_path: Path) -> dict[str, dict[str, Any]]:
    """The ``claims`` half of ``ruling_claim_events``."""
    return ruling_claim_events(events_path)[0]


def _event_time(event: Mapping[str, Any]) -> datetime:
    at = datetime.fromisoformat(str(event["at"]).replace("Z", "+00:00"))
    return at if at.tzinfo is not None else at.replace(tzinfo=UTC)


def is_latest_change(ruling: Mapping[str, Any], claim: Mapping[str, Any] | None,
                     copies: Mapping[str, tuple[str, str]]) -> bool:
    """Whether the fact's latest filed claim is this ruling's own: filed by the owner-ruling
    filer under its rule, with the ruling's value and state and the copies its resolved
    attempts read. Only an admitted change files a claim, so an agreed read that the gate
    then refused supersedes nothing, while an applied change, or a later ruling, does; a
    ruling copied back over it does not stand."""
    if not isinstance(claim, Mapping):
        return False
    collector = claim.get("collector") or {}
    refs = {(str(r.get("source_id")), str(r.get("snapshot_ref")))
            for r in claim.get("sources") or () if isinstance(r, Mapping)}
    return (collector.get("agent") == AGENT and collector.get("method") == RULE
            and _exact(claim.get("value")) == _exact(ruling["value"])
            and claim.get("state") == ruling["state"]
            and refs == {(sid, copy[0]) for sid, copy in copies.items()})


def resolved_attempts(ruling: Mapping[str, Any],
                      attempts: Sequence[Mapping[str, Any]]) -> dict[str, Mapping[str, Any]]:
    """The attempts a ruling names, by id (``resolve_id``). Unknown ids are absent, and so is a
    line that has no id."""
    resolves = ruling.get("resolves")
    wanted = set(resolves) if isinstance(resolves, list) else set()
    return {i: a for a in attempts if (i := resolve_id(a)) is not None and i in wanted}


def resolve_id(entry: Mapping[str, Any]) -> str | None:
    """The id a ruling names a logged line by: a template @2 line (``decision.proof.is_v2``) by
    its ``quarantine_clearing.line_hash`` as the gate writes it (``_written_id``; ``None`` for a
    ``Logged`` line whose exact text is another spelling), any other line by its
    ``attempt_id``."""
    from decision.proof import is_v2

    return _written_id(entry) if is_v2(entry) else attempt_id(entry)


def proof_scope(subject: str, facet: str, epoch: str,
                attempts: Sequence[Mapping[str, Any]]) -> tuple[str, ...]:
    """The epochs a template @2 conflict in ``epoch`` is counted in: ``epoch`` and, for a re-read
    epoch ``reread:<hash>``, the epoch of the read a proof block in it rests on. That read is the
    latest line of this subject and fact in another epoch whose ``text_sha256`` is that hash, a
    complete @2 harness read by two distinct known families (``proof._counted``) with an id
    (``_written_id``), whose outcome files a value or an agreed silence, or a found-by-one read a
    confirmation line says yes to (``_says_yes``): the reads ``proof_record.proof_problem`` lets
    a block rest on. For a fact whose proof block rests on that read these are the epochs the
    gate entry counts a conflict in (``proof_gate._scope``: the fact's epoch and its block's);
    the filer refuses a ruling on a proved fact whose block's epoch is another."""
    from decision.cited_reader import CONFIRM_TEMPLATE
    from decision.proof import _counted

    if not _REREAD_EPOCH.fullmatch(epoch):
        return (epoch,)
    text = epoch[len("reread:"):]
    mine = [a for a in attempts if isinstance(a, Mapping)
            and (a.get("subject"), a.get("facet")) == (subject, facet)]
    checks = [a for a in mine if a.get("template") == CONFIRM_TEMPLATE
              and _written_id(a) is not None]
    rests: Mapping[str, Any] | None = None
    for entry in mine:
        if not (_counted(entry) and entry.get("text_sha256") == text
                and isinstance(entry.get("epoch"), str) and entry["epoch"] != epoch):
            continue
        line_id = _written_id(entry)
        if line_id is None:
            continue
        outcome = entry.get("outcome")
        if outcome in ("filed", "silence") or (outcome == "found_by_one" and any(
                _says_yes(check, entry, line_id, subject, facet) for check in checks)):
            rests = entry
    return (epoch,) if rests is None else (epoch, rests["epoch"])


def conflict_lines(subject: str, facet: str, epoch: str,
                   attempts: Sequence[Mapping[str, Any]]) -> tuple[str, ...] | None:
    """The line hashes ``decision.proof.conflict`` names among the lines of this subject and fact
    in ``proof_scope``, each line by its exact text where the log gave it (``Logged``), else as
    the gate writes it, or ``None`` when no two proved values differ there. Raises
    ``ValueError`` on a line it cannot read: a template @2 line whose exact text is not as the
    gate writes it, or one ``proof.conflict`` refuses."""
    from decision.proof import conflict, is_v2
    from decision.quarantine_clearing import _written

    scope = proof_scope(subject, facet, epoch, attempts)
    entries = [a for a in attempts if isinstance(a, Mapping)
               and (a.get("subject"), a.get("facet")) == (subject, facet)
               and a.get("epoch") in scope]
    raws: list[str] = []
    for entry in entries:
        written = _written(entry)
        raw = getattr(entry, "raw", None)
        if is_v2(entry) and raw is not None and raw != written:
            raise ValueError("a template @2 line is not written as the gate writes it")
        raws.append(written if raw is None else raw)
    try:
        return conflict(entries, facet, raws=raws)
    except TypeError as error:
        raise ValueError(f"a template @2 line cannot be read: {type(error).__name__}") from None


def source_copies(ruling: Mapping[str, Any], attempts: Sequence[Mapping[str, Any]],
                  sources: Mapping[str, str]) -> dict[str, tuple[str, str]]:
    """``source_id -> (snapshot_ref, retrieved_at)``: the copy the latest resolved attempt on
    that source's URL read. A source no resolved attempt read is absent."""
    by_url: dict[str, Mapping[str, Any]] = {}
    found = resolved_attempts(ruling, attempts).values()
    # By instant (MODEL-607): two spellings of one zone order as the times they name.
    for entry in sorted(found, key=lambda a: _at(a) or datetime.min.replace(tzinfo=UTC)):
        by_url[str(entry.get("url"))] = entry
    out = {}
    for source_id in ruling.get("source_ids") or ():
        entry = by_url.get(sources.get(source_id, ""))
        if entry is not None:
            out[source_id] = (f"sha256:{entry.get('page_sha256')}", str(entry.get("at")))
    return out


def prior_claim(claim: Mapping[str, Any] | None,
                history: Sequence[Mapping[str, Any]]) -> Mapping[str, Any] | None:
    """The fact's claim as it stood before the ruling: the latest ``collected`` claim in
    ``history`` (the fact's queue events, in queue order) before the ruling's own claim, which
    must be the latest. ``None`` when the ruling's claim is not there or nothing came before."""
    collected = [e.get("claim") for e in history
                 if isinstance(e, Mapping) and e.get("event") == "collected"]
    if not collected or not isinstance(claim, Mapping) or _exact(collected[-1]) != _exact(claim):
        return None
    before = collected[:-1]
    return before[-1] if before and isinstance(before[-1], Mapping) else None


def ruling_copies(ruling: Mapping[str, Any], attempts: Sequence[Mapping[str, Any]],
                  sources: Mapping[str, str],
                  before: Mapping[str, Any] | None) -> dict[str, tuple[str, str]]:
    """``source_copies``, and for each ruling source no resolved attempt read, the copy the
    fact's claim cited before the ruling (``prior_claim``: a ``sha256:`` ref and a zoned read
    time), never one the ruling's own records name. A source neither gives is absent, so the
    fact does not stand on it."""
    out = source_copies(ruling, attempts, sources)
    refs = {str(r.get("source_id")): r for r in before.get("sources") or ()
            if isinstance(r, Mapping)} if isinstance(before, Mapping) else {}
    for source_id in ruling.get("source_ids") or ():
        ref = refs.get(source_id)
        if source_id in out or ref is None:
            continue
        snapshot, at = str(ref.get("snapshot_ref") or ""), ref.get("retrieved_at")
        if snapshot.startswith("sha256:") and _HEX.fullmatch(snapshot[7:]) \
                and _same_instant(at, at):
            out[source_id] = (snapshot, str(at))
    return out


def _day(value: Any) -> date | None:
    if not isinstance(value, str):
        return None
    try:
        day = date.fromisoformat(value)
    except ValueError:
        return None
    return day if day.isoformat() == value else None


def _at(entry: Mapping[str, Any]) -> datetime | None:
    try:
        at = datetime.fromisoformat(str(entry.get("at")))
    except ValueError:
        return None
    return at if at.tzinfo is not None else None


def ruling_fields_problem(ruling: Any, *, today: date | None = None,
                          max_score: Any = None) -> tuple[str, str] | None:
    """``(reason, detail)`` when a ruling line's own fields are not valid, else ``None``: its
    shape, owner, ticket, basis, day, facet, state and value. These are the checks of
    ``ruling_problem`` that read no attempt, source or page; the filer runs them before it
    fetches a page (MODEL-646)."""
    from decision.board_ruling import is_board_facet, value_problem
    from decision.cited_change import _facet, _value_fits

    if not isinstance(ruling, Mapping) or set(ruling) not in (set(FIELDS),
                                                               {*FIELDS, SECTION}):
        return "malformed", f"a ruling has exactly {len(FIELDS)} fields, and may add a section"
    if not all(isinstance(ruling[k], str) and ruling[k] for k in ("subject", "facet", "epoch")):
        return "malformed", "subject, facet and epoch are text"
    if ruling["ruled_by"] not in OWNERS:
        return "not_owner", "ruled_by is not an owner"
    if not isinstance(ruling["ticket"], str) or not _TICKET.fullmatch(ruling["ticket"]):
        return "no_ticket", "the ticket is not a MODEL ticket"
    basis = ruling["basis"]
    if not isinstance(basis, str) or not basis.strip() or len(basis) > MAX_BASIS \
            or "\n" in basis or "://" in basis:
        return "basis_invalid", f"the basis is one line of at most {MAX_BASIS} characters, no URL"
    ruled = _day(ruling["ruled_at"])
    today = today or datetime.now(UTC).date()
    if ruled is None or ruled > today:
        return "bad_ruling_date", "ruled_at is not a day, or is in the future"
    if is_board_facet(ruling["facet"]):
        problem = value_problem(ruling, max_score)
        if problem is not None:
            return problem
    else:
        facet = _facet(ruling["facet"])
        if facet is None:
            return "unknown_facet", "the facet is not registered"
        if ruling["state"] not in STATES:
            return "value_invalid", f"the state is not one of {len(STATES)} a ruling may set"
        if is_state(ruling["state"], "not_disclosed"):
            if ruling["value"] is not None:
                return "value_invalid", "a not_disclosed ruling has no value"
        elif ruling["value"] is None or _value_fits(ruling["value"], facet) is not None:
            return "value_invalid", "the value is not a value of the facet's type"
    return None


def ruling_problem(ruling: Any, *, attempts: Sequence[Mapping[str, Any]],
                   sources: Mapping[str, str], today: date | None = None,
                   max_score: Any = None, cited: Collection[str] = (),
                   legacy: Collection[str] | None = None) -> tuple[str, str] | None:
    """``(reason, detail)`` when the line is not a valid ruling, else ``None``. ``sources``
    maps registered source ids to URLs. Details carry counts and field names only. A ruling on a
    board reading (facet ``benchmark:<id>``, MODEL-569) states a score in the board's range
    (``decision.board_ruling.value_problem``; ``max_score`` is the board's); every other check
    is the fact ruling's. ``cited`` names the sources the fact cites: a ruling may cite those
    beyond the pages its resolved attempts read (none, by default). ``legacy`` names the untagged
    legacy splits a fact ruling may rest on; ``None`` takes them from ``attempts`` itself, when it
    is the attempt log as ``read_lines`` read it (its ``legacy``, from the same bytes), as the
    owner-rulings check calls it, and none otherwise.

    A ruling that resolves a template @2 line (``decision.proof.is_v2``, found by its line hash:
    ``resolve_id``) resolves template @2 lines only, of a fact, by ``_proof_problem``."""
    from decision.board_ruling import is_board_facet
    from decision.proof import is_v2
    from decision.retention import cite_only_status

    problem = ruling_fields_problem(ruling, today=today, max_score=max_score)
    if problem is not None:
        return problem
    ruled = _day(ruling["ruled_at"])
    resolves, source_ids = ruling["resolves"], ruling["source_ids"]
    if not isinstance(resolves, list) or not resolves \
            or not all(isinstance(i, str) and _ATTEMPT.fullmatch(i) for i in resolves) \
            or len(set(resolves)) != len(resolves):
        return "no_disagreement", "resolves names no attempt id, or repeats one"
    found = resolved_attempts(ruling, attempts)
    key = (ruling["subject"], ruling["facet"], ruling["epoch"])
    if len(found) != len(resolves):
        return "no_disagreement", \
            f"{len(resolves) - len(found)} resolved id(s) name no logged attempt"
    if legacy is None:
        legacy = getattr(attempts, "legacy", frozenset())
    proofs = [entry for entry in found.values() if is_v2(entry)]
    if proofs and (len(proofs) != len(found) or is_board_facet(ruling["facet"])):
        return "no_disagreement", "a ruling resolves template @2 lines only, and only of a fact"
    if proofs:
        problem = _proof_problem(ruling, proofs, attempts, ruled)
        if problem is not None:
            return problem
    # A template @1 ruling's lines, each a split of its key, by the gate's own count.
    for entry in () if proofs else found.values():
        if (entry.get("subject"), entry.get("facet"), entry.get("epoch")) != key:
            return "no_disagreement", "a resolved attempt is for another subject, facet or epoch"
        # A fact's split is what the fact gate counts (MODEL-491); a board reading keeps the
        # harness-only test of MODEL-569.
        split = disagreed(entry, ruling["facet"]) if is_board_facet(ruling["facet"]) \
            else is_split(entry, ruling["facet"], legacy=legacy or frozenset())
        if not split:
            return "no_disagreement", "a resolved attempt is not one the gate counts as a split"
        at = _at(entry)
        if at is None or not _HEX.fullmatch(str(entry.get("page_sha256") or "")):
            return "no_disagreement", "a resolved attempt has no zoned time or page hash"
        if at.astimezone(UTC).date() > ruled:
            return "bad_ruling_date", "ruled_at is before an attempt it resolves"
    if not isinstance(source_ids, list) or not source_ids \
            or not all(isinstance(s, str) and s for s in source_ids) \
            or len(set(source_ids)) != len(source_ids):
        return "source_mismatch", "source_ids names no source, or repeats one"
    urls = []
    # MODEL-607: a ruling with a section is on pages whose hosts retain copies; any other ruling
    # is on cite-only pages, as before. Never a mix: each kind keeps its own evidence.
    retaining = SECTION in ruling
    for source_id in source_ids:
        url = sources.get(source_id)
        if url is None:
            return "source_mismatch", "a source is not in the source registry"
        if cite_only_status(url) is not (not retaining):
            return "source_mismatch", ("a source is not on a host that retains copies"
                                       if retaining else "a source is not on a cite-only host")
        urls.append(url)
    read = {str(entry.get("url")) for entry in found.values()}
    if not read <= set(urls):
        return "source_mismatch", "a page a resolved attempt read is not among the sources"
    allowed = set(cited)
    if any(url not in read and source_id not in allowed
           for source_id, url in zip(source_ids, urls)):
        return "source_mismatch", "a source is neither a page a resolved attempt read nor one " \
            "the fact cites"
    if retaining:
        return section_problem(ruling, list(found.values()))
    return None


def _proof_problem(ruling: Mapping[str, Any], resolved: Sequence[Mapping[str, Any]],
                   attempts: Sequence[Mapping[str, Any]], ruled: date) -> tuple[str, str] | None:
    """``(reason, detail)`` when a ruling on template @2 lines does not rule a conflict the gate
    logged, else ``None`` (MODEL-646). The ruling is of a known value; each resolved line is of
    its subject and fact, in its epoch or, for a re-read epoch, the epoch of the read a proof
    block in it rests on (``proof_scope``), read through the harness from the gate's own fetch
    (``own_fetch`` true, not seeded) with a zoned time no later than the ruling day and its page
    and text hashes; the resolved line hashes are exactly those ``decision.proof.conflict``
    names there (``conflict_lines``; a log it cannot read is ``registry_lookup_failed``), so a
    line a stale line names is never resolved; and the ruled value is one a reader proved on a
    resolved line, by ``decision.proof.value_key``."""
    from decision.proof import value_key

    subject, facet, epoch = ruling["subject"], ruling["facet"], ruling["epoch"]
    if not has_value(ruling["state"]) or ruling["value"] is None:
        return "value_invalid", "a ruling on a template @2 conflict rules one of its proved values"
    scope = proof_scope(subject, facet, epoch, attempts)
    for entry in resolved:
        if (entry.get("subject"), entry.get("facet")) != (subject, facet) \
                or entry.get("epoch") not in scope:
            return "no_disagreement", "a resolved line is for another subject, fact or epoch"
        at = _at(entry)
        if entry.get("harness") is not True or entry.get("seeded") is True \
                or entry.get("own_fetch") is not True or at is None \
                or not all(_HEX.fullmatch(str(entry.get(k) or ""))
                           for k in ("page_sha256", "text_sha256")):
            return "no_disagreement", "a resolved line is not a read the harness made from the " \
                "gate's own fetch, with a zoned time and its page and text hashes"
        if at.astimezone(UTC).date() > ruled:
            return "bad_ruling_date", "ruled_at is before a line it resolves"
    try:
        named = conflict_lines(subject, facet, epoch, attempts)
    except ValueError as error:
        return "registry_lookup_failed", f"the attempt log: {error}"
    if named is None or set(named) != set(ruling["resolves"]):
        return "no_disagreement", "resolves is not exactly the lines of a template @2 conflict " \
            "in this epoch"
    want = value_key(ruling["value"], facet)
    if not any(value_key(reader.get("value"), facet) == want
               for entry in resolved for reader in entry.get("readers") or ()
               if isinstance(reader, Mapping) and reader.get("proof") == "proved"):
        return "value_invalid", "the ruled value is not a value a reader proved"
    return None


def value_in_text(value: Any, text: str) -> bool:
    """Whether ``value`` appears verbatim in ``text`` (MODEL-607): a text value as written, as a
    whole token (an edge that is a letter, digit or underscore is not next to another one, so
    ``pro`` is not in ``proprietary``); a whole number as its digits, plain or grouped by commas
    in threes (``1000000`` or ``1,000,000``), not inside a longer number. Any other value (a
    boolean, a list, a fraction) has no verbatim form here, and never appears."""
    if isinstance(value, bool) or not isinstance(text, str):
        return False
    if isinstance(value, str):
        if not value.strip():
            return False
        before = r"(?<!\w)" if re.match(r"\w", value[0]) else ""
        after = r"(?!\w)" if re.match(r"\w", value[-1]) else ""
        return re.search(before + re.escape(value) + after, text) is not None
    if isinstance(value, int):
        forms = {str(value), f"{value:,}"}
        return any(re.search(rf"(?<![0-9.,]){re.escape(form)}(?![0-9]|[.,][0-9])", text)
                   for form in forms)
    return False


def section_problem(ruling: Mapping[str, Any],
                    resolved: Sequence[Mapping[str, Any]]) -> tuple[str, str] | None:
    """``(reason, detail)`` when a ruling on a retaining page does not rest on its section and its
    readers, else ``None`` (MODEL-607). ``resolved`` are the attempts it resolves, each already a
    split of this key that ``ruling_problem`` checked.

    - the ruling is of a known value: an absence is never ruled here;
    - each resolved attempt is a split ``ruling_problem`` admits (``is_split``: tagged ``split`` by
      the gate, or a line of the attempt log's pinned legacy prefix; an untagged later line is no
      split), and one of its two readers stated the ruled value: a ruling never contradicts both
      readers, and a reader that stated nothing (``None``) is not the reading it rests on;
    - the section names the copy the latest resolved attempt read (``page_sha256``), a byte range
      whose length is its text's, the text's own hash, at most ``MAX_SECTION_BYTES``;
    - the ruled value appears verbatim in the text (``value_in_text``);
    - where this run holds the retained copy (``sources.configured_copy_store``), the text is
      exactly the copy's bytes in the range. The filer always cuts it from the copy itself; a
      run without the copy relies on the line as the filer appended it, as it relies on the
      attempt log's hashes.

    A ruling on template @2 lines (``decision.proof.is_v2``) is checked by ``_proof_section``."""
    from decision.board_ruling import is_board_facet
    from decision.proof import is_v2

    facet = str(ruling.get("facet"))
    if is_board_facet(facet):
        return "section_invalid", "a board reading is not ruled on a retaining page here"
    if not has_value(ruling.get("state")) or ruling.get("value") is None:
        return "value_invalid", "a ruling on a retaining page rules a known value, never an " \
            "absence"
    if not resolved:
        return "no_disagreement", "a ruling on a retaining page resolves a logged split"
    if any(is_v2(entry) for entry in resolved):
        return _proof_section(ruling, resolved)
    want = _canonical(ruling["value"], facet)
    for entry in resolved:
        stated = [r.get("value") for r in entry.get("readers") or ()
                  if isinstance(r, Mapping) and r.get("value") is not None]
        if not any(_canonical(v, facet) == want for v in stated):
            return "value_invalid", "the ruled value is neither reader's stated value"
    latest = max(resolved, key=lambda a: _at(a) or datetime.min.replace(tzinfo=UTC))

    def of_latest(section: Mapping[str, Any]) -> tuple[str, str] | None:
        # Attempts at one instant are one "latest": they must have read one copy, so whichever
        # the fact cites (``source_copies``) is the copy the section is cut from.
        if len({a.get("page_sha256") for a in resolved if _at(a) == _at(latest)}) != 1:
            return "section_invalid", "resolved attempts at the latest instant read different " \
                "copies"
        if section.get("page_sha256") != latest.get("page_sha256") \
                or not _HEX.fullmatch(str(section.get("page_sha256") or "")):
            return "section_invalid", "the section is not of the copy the latest resolved " \
                "attempt read"
        return None

    section = ruling.get(SECTION)
    encoded = _section_shape(section, of_latest)
    if isinstance(encoded, tuple):
        return encoded
    if not value_in_text(ruling["value"], section["text"]):
        return "section_invalid", "the ruled value does not appear verbatim in the section"
    # The filer cut the text from the copy's own bytes (``cut_section``).
    return _held_copy_problem(section, section["start"], section["end"], encoded)


def _section_shape(section: Any,
                   page_problem: Callable[[Mapping[str, Any]], tuple[str, str] | None]
                   ) -> tuple[str, str] | bytes:
    """The section's text as UTF-8 bytes, or ``(reason, detail)`` when its shape is wrong. Both
    paths (``section_problem``, ``_proof_section``) check, in this order: exactly
    ``SECTION_FIELDS``; ``page_problem``, the path's own check of the page the section names;
    a non-empty text and an integer byte range; a range whose length is the text's, at most
    ``MAX_SECTION_BYTES``; the text's own hash."""
    if not isinstance(section, Mapping) or set(section) != set(SECTION_FIELDS):
        return "section_invalid", f"a section has exactly {len(SECTION_FIELDS)} fields"
    problem = page_problem(section)
    if problem is not None:
        return problem
    text, start, end = section.get("text"), section.get("start"), section.get("end")
    if not isinstance(text, str) or not text \
            or any(isinstance(v, bool) or not isinstance(v, int) for v in (start, end)):
        return "section_invalid", "the section has no text or no byte range"
    encoded = text.encode("utf-8")
    if not 0 <= start < end or end - start != len(encoded) or len(encoded) > MAX_SECTION_BYTES:
        return "section_invalid", "the section's range is not its text's, or is too long"
    if section.get("sha256") != hashlib.sha256(encoded).hexdigest():
        return "section_invalid", "the section's hash is not its text's"
    return encoded


def _proof_section(ruling: Mapping[str, Any],
                   resolved: Sequence[Mapping[str, Any]]) -> tuple[str, str] | None:
    """``section_problem`` for a ruling on template @2 lines (MODEL-646). The section has
    exactly ``SECTION_FIELDS``: a page hash, a byte range whose length is its text's, the text's
    own hash, at most ``MAX_SECTION_BYTES``. Its text holds, folded, the quote of a reader that
    proved the ruled value (``decision.proof.value_key``) on a resolved line: in the section's
    own page lines (``page_lines.page_lines``, each line's text folded), a run of the quote
    span's ``length`` whose sha256 is its ``sha256``, as the gate finds a quote on a page. A
    table row's quote is in those lines, never in the markup. The filer cut the section from the
    gate's own fresh fetch of the proving read's page, whose visible text (``text_sha256``) is
    the text the read read; where this run holds the retained copy the section names, the text
    must be its bytes in the range."""
    from decision.cited_reader import sha256
    from decision.page_lines import fold, page_lines
    from decision.proof import value_key

    facet = str(ruling.get("facet"))
    def names_a_page(section: Mapping[str, Any]) -> tuple[str, str] | None:
        if not _HEX.fullmatch(str(section.get("page_sha256") or "")):
            return "section_invalid", "the section names no page hash"
        return None

    section = ruling.get(SECTION)
    encoded = _section_shape(section, names_a_page)
    if isinstance(encoded, tuple):
        return encoded
    want = value_key(ruling["value"], facet)
    spans = [span for entry in resolved for reader in entry.get("readers") or ()
             if isinstance(reader, Mapping) and reader.get("proof") == "proved"
             and value_key(reader.get("value"), facet) == want
             for span in reader.get("spans") or ()
             if isinstance(span, Mapping) and span.get("role") == "quote"]
    lines = [fold(line.text) for line in page_lines(encoded).lines]

    def holds(span: Mapping[str, Any]) -> bool:
        length, digest = span.get("length"), span.get("sha256")
        return type(length) is int and length >= 1 and _HEX.fullmatch(str(digest or "")) \
            is not None and any(sha256(line[i:i + length]) == digest
                                for line in lines for i in range(len(line) - length + 1))

    if not any(holds(span) for span in spans):
        return "section_invalid", "the section does not hold the quote that proved the ruled " \
            "value"
    return _held_copy_problem(section, section["start"], section["end"], encoded)


def _held_copy_problem(section: Mapping[str, Any], start: int, end: int,
                       encoded: bytes) -> tuple[str, str] | None:
    """Where this run holds the retained copy the section names (the configured copy store),
    the section's text must be those bytes in its range."""
    from decision.sources import configured_copy_store

    store, ref = configured_copy_store(), f"sha256:{section['page_sha256']}"
    try:
        held = store is not None and store.has(ref)
        if held and store.get(ref)[start:end] != encoded:
            return "section_invalid", "the section is not the retained copy's bytes"
    except (OSError, ValueError):
        return "section_invalid", "the retained copy cannot be read"
    return None


def cut_section(page: bytes, start: int, end: int) -> dict[str, Any]:
    """The ``section`` of a ruling, cut from the retained copy's own bytes (the filer's step):
    the copy's hash, the byte range, the text and its hash. Raises ``ValueError`` on a range
    outside the copy, or one that does not cut whole UTF-8 characters."""
    if not 0 <= start < end <= len(page):
        raise ValueError("the section is outside the copy")
    raw = page[start:end]
    text = raw.decode("utf-8")  # strict: a cut inside a character raises
    return {"page_sha256": hashlib.sha256(page).hexdigest(), "start": start, "end": end,
            "sha256": hashlib.sha256(raw).hexdigest(), "text": text}


def admits(fact: Mapping[str, Any], subject: str, *, rulings: Sequence[Mapping[str, Any]],
           attempts: Sequence[Mapping[str, Any]], sources: Mapping[str, str],
           verdicts: Mapping[tuple[str, str, str], Any] | None = None,
           claims: Mapping[str, Mapping[str, Any]] | None = None,
           today: date | None = None,
           reopened: Collection[tuple[str, str]] = frozenset(),
           history: Mapping[str, Sequence[Mapping[str, Any]]] | None = None,
           legacy: Collection[str] | None = None) -> bool:
    """Whether a fact carrying ``derivation.owner_ruling`` stands on a valid ruling.

    ``subject`` is the fact's owner as the build places it (the card's model id, or the
    offering row's own id), never the fact's stored subject. Exactly one ruling line is
    for this subject, facet and the fact's epoch (rule 15's, never the block's, from a
    cited-change block the attempt log shows the gate made: ``cited_change_logged``; or a
    reopened epoch that extends it, ``ruled_epoch``, MODEL-562, only when the rolling re-read
    recorded exactly that epoch for this fact: ``(fact id, epoch)`` is in ``reopened``,
    ``decision.ruling_reread.Records``, the same rule the gate applies; or, for a fact with no
    cited-change block, the re-read epoch its block names when ``rulings`` holds a ruling on
    template @2 lines for it, ``ruled_epoch``, MODEL-646); the
    block is that line; the ruling is valid and the latest admitted change (its claim is the
    fact's latest, ``is_latest_change``; ``claims`` is ``latest_ruling_claims``); the fact's
    stored id (when any) is its location id; its value and state are exactly the ruling's;
    it cites exactly the ruling's sources, each at the copy its resolved attempt read; and,
    as the filer refuses, no value of the fact holds an unresolved mismatch or unreachable
    verdict. ``verdicts`` is the ranked verification log
    (``decision.snapshot._Compiler._verification_log``, the build's own index). A ruling
    for another subject, facet or epoch admits nothing."""
    from decision.cited_change import held_verdicts

    block = ruling_block(fact)
    if block is None:
        return False
    facet = str(fact.get("facet"))
    stored = fact.get("id")
    stored_subject = (fact.get("subject") or {}).get("id") \
        if isinstance(fact.get("subject"), Mapping) else None
    if (stored is not None and stored != f"{subject}#{facet}") \
            or (stored_subject is not None and stored_subject != subject):
        return False
    if not cited_change_logged(fact, subject, attempts):
        return False
    epoch = ruled_epoch(fact, subject=subject, rulings=rulings, attempts=attempts)
    if epoch != _ruled_base(fact, subject, rulings, attempts) \
            and (f"{subject}#{facet}", epoch) not in reopened:
        return False
    key = (subject, facet, epoch)
    lines = [r for r in rulings if (r.get("subject"), r.get("facet"), r.get("epoch")) == key]
    if len(lines) != 1:
        return False
    ruling = lines[0]
    if _exact(dict(block)) != _exact(dict(ruling)):
        return False
    claim = (claims or {}).get(f"{subject}#{facet}")
    # Sources beyond the pages the resolved attempts read are checked against the fact as it
    # stood before the ruling (its earlier claim), as the filer checks them, never against the
    # ruled fact or the ruling's own claim.
    before = prior_claim(claim, (history or {}).get(f"{subject}#{facet}", ()))
    cited = [str(r.get("source_id")) for r in (before or {}).get("sources") or ()
             if isinstance(r, Mapping)]
    if ruling_problem(ruling, attempts=attempts, sources=sources, today=today,
                      cited=cited, legacy=legacy) is not None:
        return False
    if fact.get("state") != ruling["state"] or _exact(fact.get("value")) != _exact(ruling["value"]):
        return False
    ids = [f"{subject}#{facet}", *([stored] if isinstance(stored, str) else [])]
    try:
        if held_verdicts(verdicts or {}, ids, fact):
            return False
    except (KeyError, TypeError, AttributeError):
        return False
    copies = ruling_copies(ruling, attempts, sources, before)
    if not is_latest_change(ruling, claim, copies):
        return False
    refs = [r for r in fact.get("sources") or () if isinstance(r, Mapping)]
    if sorted(str(r.get("source_id")) for r in refs) != sorted(ruling["source_ids"]) \
            or set(copies) != set(ruling["source_ids"]):
        return False
    for ref in refs:
        snapshot, at = copies[str(ref["source_id"])]
        if ref.get("snapshot_ref") != snapshot or not _same_instant(ref.get("retrieved_at"), at):
            return False
    return True


# --- one admission and one served form, for the snapshot and the site ----------------------------


def ruling_cutoff(as_of: date | None = None) -> date:
    """The last day whose rulings a build may know: ``as_of``, never later than the UTC day."""
    today = datetime.now(UTC).date()
    return min(as_of, today) if as_of is not None else today


def stands_at(fact: Mapping[str, Any], subject: str, cutoff: date,
              inputs: RulingInputs) -> bool:
    """Whether a build that knows the record up to ``cutoff`` knows the fact's ruling: the
    ruling is dated on or before ``cutoff``, and so is its own claim line, both filed (the
    latest ``collected`` event for the fact) and checked (a ``verified`` or ``cited`` event
    after it). A backdated ruling is not known before its claim was filed. Nothing is
    restored: a ruled fact a build does not know yet is withheld."""
    from datetime import time

    block = ruling_block(fact)
    day = _day(block.get("ruled_at")) if block is not None else None
    if day is None or day > cutoff:
        return False
    fid = f"{subject}#{fact.get('facet')}"
    claim = inputs.claims.get(fid)
    end = datetime.combine(cutoff, time.max, tzinfo=UTC)
    filed = checked = None
    for event in inputs.history.get(fid, ()):
        if event.get("event") == "collected":
            filed = _event_time(event) if claim is not None \
                and _exact(event.get("claim")) == _exact(claim) else None
            checked = None
        elif filed is not None and checked is None \
                and event.get("outcome") in ("verified", "cited"):
            checked = _event_time(event)
    return filed is not None and checked is not None and filed <= end and checked <= end


def has_ruling(fact: Mapping[str, Any]) -> bool:
    """The fact claims an owner ruling (``derivation.owner_ruling`` present, well formed or not)."""
    derivation = fact.get("derivation") if isinstance(fact, Mapping) else None
    return isinstance(derivation, Mapping) and "owner_ruling" in derivation


def retaining_ruling(fact: Mapping[str, Any]) -> bool:
    """The fact claims a ruling on a retaining page (its block carries a ``section``, MODEL-607).
    Its references are cited only through the ruling: the build and the site give it the
    citation of every reference (``decision.citation.citation_of``) and then ask ``admits``,
    as for any ruled fact; one that does not stand is withheld."""
    block = ruling_block(fact)
    return block is not None and SECTION in block


def has_internal(fact: Mapping[str, Any]) -> bool:
    """The fact claims an owner ruling, or carries a cited-change block a quarantine clearing
    made (MODEL-552: the block names its ``clearing_epoch``) or a retained-page correction made
    (MODEL-573, ``decision.retained_correction.RULE``), or a proof block (MODEL-646,
    ``decision.proof_record.is_proof``), or a cited-change block whose ``template`` is
    ``decision.cited_reader.TEMPLATE_V2``, whatever its rule. Each is served without it."""
    from decision.cited_reader import TEMPLATE_V2
    from decision.proof_record import is_proof
    from decision.retained_correction import is_correction

    derivation = fact.get("derivation") if isinstance(fact, Mapping) else None
    block = derivation.get("cited_change") if isinstance(derivation, Mapping) else None
    return has_ruling(fact) or (isinstance(block, Mapping) and "clearing_epoch" in block) \
        or is_correction(fact) or is_proof(fact) \
        or (isinstance(block, Mapping) and block.get("template") == TEMPLATE_V2)


def served_fact(fact: Mapping[str, Any]) -> dict[str, Any]:
    """The fact as it is published. A ruled fact, one a quarantine clearing made, or one that
    carries a proof block (``has_internal``), is published as a cited fact filed without a
    derivation is: the ruling, the cited-change block and the proof block (previous values,
    reader outputs, prompt hashes, manifests, epochs, and on a page we may keep the quoted
    words) are internal. Others are unchanged."""
    if has_internal(fact):
        return {k: v for k, v in fact.items() if k != "derivation"}
    return dict(fact)


@dataclass(frozen=True)
class RulingInputs:
    """What admission reads besides the fact: the ruling lines, the rule-15 attempt log, the
    facts whose latest claim is a ruling's, and the ranked verification log."""

    rulings: tuple[Mapping[str, Any], ...] = ()
    attempts: tuple[Mapping[str, Any], ...] = ()
    claims: Mapping[str, Mapping[str, Any]] = field(default_factory=dict)
    verdicts: Mapping[tuple[str, str, str], Any] = field(default_factory=dict)
    #: Fact id -> its queue events, for the facts in ``claims`` (``ruling_claim_events``).
    history: Mapping[str, Sequence[Mapping[str, Any]]] = field(default_factory=dict)
    #: ``(fact id, epoch)`` of every reopened epoch the rolling re-read recorded (MODEL-562,
    #: ``decision.ruling_reread.Records``): a ruling in a reopened epoch stands only on one.
    reopened: frozenset[tuple[str, str]] = frozenset()
    #: The ``attempt_id`` of each line of the attempt log's pinned legacy prefix
    #: (``hold_evidence.legacy_ids``): the untagged splits a ruling may still rest on.
    legacy: frozenset[str] = frozenset()


def read_ruling_inputs(root: Path, *, verdicts: bool = True,
                       private: bool = False) -> RulingInputs:
    """``RulingInputs`` from a data checkout. With no ruling line, nothing else is read.
    ``private`` ranks the verification log by MODEL-491's rule; the caller states it.
    Raises ``ValueError``, ``KeyError`` or ``TypeError`` on a malformed log."""
    from decision.cited_reader import ATTEMPTS_FILE

    root = Path(root)
    rulings = read_lines(root / RULINGS_FILE)
    if not rulings:
        return RulingInputs()
    ranked: Mapping[tuple[str, str, str], Any] = {}
    if verdicts:
        from decision.cited_change import VERIFICATION_LOG
        from decision.snapshot import _Compiler

        ranked = _Compiler._verification_log(read_json_log(root / VERIFICATION_LOG),
                                             retire=private)
    from decision.ruling_reread import Records

    claims, history = ruling_claim_events(root / "verification/queue/events.jsonl")
    attempts = read_lines(root / ATTEMPTS_FILE)
    return RulingInputs(tuple(rulings), tuple(attempts), claims, ranked, history,
                        frozenset(Records.read(root).reopened), attempts.legacy)


def ruling_refused(fact: Mapping[str, Any], subject: str, *, cited: bool, inputs: RulingInputs,
                   sources: Mapping[str, str], as_of: date | None = None) -> bool:
    """The one "ruling stands at cutoff" test for a fact that claims a ruling, for the snapshot
    and the site: refused (the fact is withheld) when it is not cited, its ruling does not
    stand as a live build checks it (``admits``: uniqueness, retrieval copies, quarantine,
    latest claim), or the build's cutoff (``ruling_cutoff(as_of)``) is before the ruling or its
    claim line (``stands_at``). A ruling dated after the UTC day is refused whatever the
    ``as_of``. A fact that claims no ruling is never refused here."""
    if not has_ruling(fact):
        return False
    return not cited or not stands_at(fact, subject, ruling_cutoff(as_of), inputs) \
        or not admits(fact, subject, rulings=inputs.rulings, attempts=inputs.attempts,
                      sources=sources, verdicts=inputs.verdicts, claims=inputs.claims,
                      reopened=inputs.reopened, history=inputs.history,
                      legacy=inputs.legacy)


def _same_instant(left: Any, right: Any) -> bool:
    def parse(value: Any) -> datetime | None:
        if isinstance(value, datetime):
            return value if value.tzinfo is not None else None
        try:
            parsed = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
        except ValueError:
            return None
        return parsed if parsed.tzinfo is not None else None

    a, b = parse(left), parse(right)
    return a is not None and b is not None and a == b
