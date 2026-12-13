"""Show the page lines a template @2 read's spans stand on, for the owner's review (MODEL-646).

``python -m scripts.show_proof --data-dir <data checkout> --line sha256:<hash>``

``--line`` is the ``quarantine_clearing.line_hash`` of a template @2 read in the attempt log
(``verification/cited-attempts.jsonl``): the id a proof block, a stale line and a ruling on a
conflict name it by. The page is fetched again by the gate's own fetch
(``cited_change._fetch``), by its host's class: a host the terms register does not class is
refused and not requested. The page is read as lines (``page_lines.page_lines``) in memory, and
each reader's spans are printed: the span's role and the line of the page it stands on. A span
that holds a ``sha256`` (a page whose host lets us keep copies) is found by it on any line; a
span with none is found by its line number and length while the page's visible text
(``cited_reader.text_sha256``) is the text the read read. A span found nowhere prints "the page
has changed".

The lines go to the terminal only. Nothing is written: no log line, no file, no copy of the
page.

Exit codes: 0 the lines were printed (a changed page included); 1 refused (no template @2 read
with that hash, a host that is not classed, a page that is not fetched); 2 bad arguments.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import sys
from collections.abc import Mapping
from pathlib import Path
from typing import Any

from decision import cited_change as gate
from decision.cited_change import CitedChange, Request
from decision.cited_reader import ATTEMPTS_FILE, sha256, text_sha256
from decision.page_lines import fold, page_lines
from decision.proof import STALE_KIND, is_v2
from decision.quarantine_clearing import AttemptLog, line_hash
from decision.retention import cite_only_status

CHANGED = "the page has changed"
_LINE_HASH = re.compile(r"sha256:[0-9a-f]{64}")


def _spans(line: Mapping[str, Any]) -> list[Mapping[str, Any]]:
    readers = line.get("readers") if isinstance(line.get("readers"), list) else []
    return [span for reader in readers if isinstance(reader, Mapping)
            for span in reader.get("spans") or () if isinstance(span, Mapping)]


def lines_for(page_bytes: bytes, line: Mapping[str, Any]) -> list[tuple[str, str | None]]:
    """Each span of ``line``'s readers, in order: its role and the page line whose folded text
    holds it, or ``None``. A span with a ``sha256`` is found by a run of its ``length`` whose
    sha256 is that hash, on the first line that has one; a span with none is its numbered line
    when that line is at least its ``length`` long and the page's visible text is the text the
    read read (``text_sha256``), and ``None`` on any other page."""
    page = page_lines(page_bytes)
    folded = [fold(item.text) for item in page.lines]
    same = text_sha256(page_bytes) == line.get("text_sha256")
    out: list[tuple[str, str | None]] = []
    for span in _spans(line):
        role, length, at = str(span.get("role")), span.get("length"), span.get("line")
        found: str | None = None
        if type(length) is int and length >= 1:
            if "sha256" in span:
                found = next((page.lines[n].text for n, text in enumerate(folded)
                              if any(sha256(text[i:i + length]) == span["sha256"]
                                     for i in range(len(text) - length + 1))), None)
            elif same and type(at) is int and 1 <= at <= len(folded) \
                    and len(folded[at - 1]) >= length:
                found = page.lines[at - 1].text
        out.append((role, found))
    return out


def _read(root: Path, digest: str) -> Mapping[str, Any] | None:
    """The template @2 read whose exact line hashes to ``digest``, or ``None``."""
    log = AttemptLog.read(root / ATTEMPTS_FILE)
    for raw, entry in zip(log.lines, log.entries, strict=True):
        if line_hash(raw) == digest and is_v2(entry) and entry.get("kind") != STALE_KIND:
            return entry
    return None


def _refuse(reason: str, detail: str) -> int:
    print(json.dumps({"outcome": "refused", "reason": reason, "detail": detail},
                     sort_keys=True))
    return 1


def main(argv: list[str] | None = None, *, request: Request | None = None) -> int:
    """``request`` is the HTTP transport of the fetch (tests inject it); the gate's own when
    ``None``."""
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    ap.add_argument("--data-dir", required=True, type=Path)
    ap.add_argument("--line", required=True, help="sha256:<hash> of the read's log line")
    try:
        args = ap.parse_args(argv)
    except SystemExit as stop:
        return 2 if stop.code else 0
    if not _LINE_HASH.fullmatch(args.line):
        print("--line is sha256: and 64 lowercase hex digits", file=sys.stderr)
        return 2
    os.environ["MODELSPEC_DATA_DIR"] = str(args.data_dir)
    try:
        line = _read(args.data_dir, args.line)
    except (OSError, ValueError) as error:
        return _refuse("registry_lookup_failed", f"attempt log: {type(error).__name__}")
    if line is None:
        return _refuse("no_line", "no template @2 read in the attempt log has that hash")
    url = str(line.get("url"))
    cite_only = cite_only_status(url)
    if cite_only is None:
        return _refuse("host_unreadable", "the read's page address does not parse")
    if cite_only is False and gate._classed_retaining(url) is not True:
        return _refuse("host_unclassed", "the host has no class in the terms register; it is "
                       "not requested")
    fetched = gate._fetch(url, request or gate._http_once, retaining=cite_only is False)
    if isinstance(fetched, CitedChange):
        return _refuse(str(fetched.reason), str(fetched.detail))
    readers = [r for r in line.get("readers") or () if isinstance(r, Mapping)]
    for reader in readers:
        print(f"{reader.get('reader_id')} ({reader.get('proof')}, {reader.get('value')!r})")
        for role, text in lines_for(fetched[0], {**line, "readers": [reader]}):
            print(f"  {role}: {text if text is not None else CHANGED}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
