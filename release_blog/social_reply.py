"""Draft-only social reply packets and their policy linter (MODEL-700).

    python -m release_blog.social_reply --breakdown breakdown.json \
        --target-url https://x.com/lab/status/1 --out packet.json
    python -m release_blog.social_reply --lint packet.json   # after editing

A packet is text for a person to read, edit and post. This module has no
platform client and no network client, and ``requires_human_publish`` is
always true (K1). ``lint_packet`` applies ``release_blog.policy`` and the
channel limits; a packet that breaks a rule is never written.
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from decision.excluded import excluded_publisher
from release_blog import policy
from release_blog.gates import guard_output
from release_blog.model import Breakdown
from release_blog.render import SNAPSHOT_FILE
from release_blog.takeaway import evidence_summary
from release_blog.tone import refused_words

DECIDE = "https://modelspec.dev/decide/"
X_LIMIT = 280
MAX_THREAD_POSTS = 8
NOTE_LIMITS = {"x_reply": X_LIMIT, "hn_note": 2000, "reddit_note": 10_000}
FIELDS = ("x_reply", "x_thread", "hn_note", "reddit_note", "og_card_ref", "target_url",
          "requires_human_publish")
_TARGET_HOSTS = frozenset({
    "x.com", "www.x.com", "twitter.com", "www.twitter.com", "news.ycombinator.com",
    "reddit.com", "www.reddit.com", "old.reddit.com",
})
_OG_CARD = re.compile(r"/og-card\.png|/blog/[a-z0-9\-]+/og-card\.png")


@dataclass(frozen=True)
class Violation:
    rule: str
    field: str
    detail: str

    def line(self) -> str:
        return f"{self.rule} {self.field}: {self.detail}"


class PolicyError(ValueError):
    def __init__(self, violations: list[Violation]):
        self.violations = violations
        super().__init__("; ".join(v.line() for v in violations))


def x_length(text: str) -> int:
    """X's weighted length: most characters past Latin and punctuation count twice.

    A URL counts at its full length, which is never less than X's own count.
    """
    return sum(1 if ord(c) <= 0x10FF or 0x2000 <= ord(c) <= 0x201F else 2 for c in text)


def _target_ok(url: object) -> bool:
    """An https announcement URL with no user, port or tracking query."""
    if not isinstance(url, str) or any(c.isspace() for c in url):
        return False
    parts = urlsplit(url)
    if parts.scheme != "https" or parts.netloc not in _TARGET_HOSTS or parts.fragment:
        return False
    if parts.netloc == "news.ycombinator.com":
        return re.fullmatch(r"id=\d+", parts.query) is not None
    return not parts.query


def _check_text(field: str, text: object, limit: int, *, weighted: bool) -> list[Violation]:
    if not isinstance(text, str) or not text.strip():
        return [Violation("SHAPE", field, "needs non-empty text")]
    found = [Violation(rule, field, what) for rule, what in policy.text_violations(text)]
    length = x_length(text) if weighted else len(text)
    if length > limit:
        found.append(Violation("LIMIT", field, f"{length} characters, limit {limit}"))
    found += [Violation("TONE", field, word) for word in refused_words(text)]
    if excluded_publisher(text):
        found.append(Violation("SOURCE", field, "names an excluded source"))
    return found


def lint_packet(packet: object) -> list[Violation]:
    """Every rule the packet breaks; empty when a person may consider posting it."""
    if not isinstance(packet, Mapping):
        return [Violation("SHAPE", "packet", "not an object")]
    found = [Violation("K1", str(key), "unknown field") for key in packet if key not in FIELDS]
    found += [Violation("SHAPE", key, "missing") for key in FIELDS if key not in packet]
    if packet.get("requires_human_publish") is not True:
        found.append(Violation("K1", "requires_human_publish", "must be true"))
    if not _target_ok(packet.get("target_url")):
        found.append(Violation("TARGET", "target_url",
                               "needs an https X, Hacker News or Reddit URL without tracking"))
    card = packet.get("og_card_ref")
    if not isinstance(card, str) or not _OG_CARD.fullmatch(card):
        found.append(Violation("K6", "og_card_ref", "must name a ModelSpec card"))
    for field, limit in NOTE_LIMITS.items():
        found += _check_text(field, packet.get(field), limit, weighted=field == "x_reply")
    thread = packet.get("x_thread")
    if not isinstance(thread, list) or not thread:
        found.append(Violation("SHAPE", "x_thread", "needs a list of posts"))
    else:
        if len(thread) > MAX_THREAD_POSTS:
            found.append(Violation("LIMIT", "x_thread",
                                   f"{len(thread)} posts, limit {MAX_THREAD_POSTS}"))
        for index, post in enumerate(thread):
            found += _check_text(f"x_thread[{index}]", post, X_LIMIT, weighted=True)
    return found


def build_packet(b: Breakdown, target_url: str) -> dict[str, Any]:
    """The draft packet for one announcement. Raises rather than return a bad one."""
    summary = evidence_summary(b)
    name = b.names.get(b.model.id, b.model.name)
    snapshot = SNAPSHOT_FILE.format(id=b.generated_from.after.snapshot_id)
    counts = (f"Benchmarks with an independent reading: {summary.independent}. "
              f"Lab-reported figures: {summary.lab}, of which not yet independently "
              f"read: {summary.unread}.")
    standing = ("Thin evidence: treat any comparison as provisional." if summary.thin
                else "Lab figures stay provisional until someone else reads them.")
    disclosure = []
    if b.disclosures.supplier:
        disclosure.append("ModelSpec has a supplier relationship with this lab.")
    if b.disclosures.early_access:
        disclosure.append("ModelSpec received early access to this model.")
    analysis = "This is ModelSpec's own analysis of alternatives, from a signed snapshot."
    links = f"Snapshot: {snapshot}\nTry your own requirements: {DECIDE}"
    note = "\n\n".join([f"{name}: what the evidence shows so far.", counts, standing,
                        analysis, *disclosure, links])
    packet = {
        "x_reply": f"{name}, checked against independent evidence. {standing} "
                   f"Compare for your job: {DECIDE}",
        "x_thread": [
            f"{name}: what the evidence shows so far. {analysis}",
            counts,
            " ".join([standing, *disclosure]),
            links,
        ],
        "hn_note": note,
        "reddit_note": note,
        "og_card_ref": "/og-card.png",
        "target_url": target_url,
        "requires_human_publish": True,
    }
    if violations := lint_packet(packet):
        raise PolicyError(violations)
    guard_output(b.sources, packet)
    return packet


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="python -m release_blog.social_reply", description=__doc__,
        formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("--breakdown", type=Path, help="a release breakdown.json")
    parser.add_argument("--target-url", help="the announcement to answer")
    parser.add_argument("--out", type=Path, help="where to write the draft packet")
    parser.add_argument("--lint", type=Path, help="check an edited packet instead")
    args = parser.parse_args(argv)
    generate = (args.breakdown, args.target_url, args.out)
    if (args.lint is None) != all(generate) or (args.lint is not None and any(generate)):
        parser.error("give --lint alone, or --breakdown, --target-url and --out")
    try:
        if args.lint is not None:
            if violations := lint_packet(json.loads(args.lint.read_text(encoding="utf-8"))):
                raise PolicyError(violations)
            print("The packet passes. A person still posts it.")
            return 0
        breakdown = Breakdown.model_validate_json(args.breakdown.read_bytes())
        packet = build_packet(breakdown, args.target_url)
        args.out.parent.mkdir(parents=True, exist_ok=True)
        args.out.write_text(json.dumps(packet, indent=2, ensure_ascii=False) + "\n",
                            encoding="utf-8")
        print(f"Draft written to {args.out}. Nothing was posted.")
        return 0
    except (OSError, ValueError) as exc:
        print(f"social_reply: refused: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main())
