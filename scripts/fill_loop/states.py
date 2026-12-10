"""The fill loop's states: the one place each work item stands (MODEL-645).

All eight states and six block reasons exist so the sets do not change when later steps
read pages; step 1 reaches ``to_search``, ``to_read``, ``resting`` and ``blocked``.
``place`` is pure: the day comes in as ``today``, and nothing it is given is written to.
"""

from __future__ import annotations

from collections.abc import Collection, Sequence
from dataclasses import dataclass
from datetime import date

from scripts.fill_loop import record
from scripts.fill_loop.config import Config
from scripts.fill_loop.hosts import Location, classed
from scripts.fill_loop.worklist import Item

STATES = ("to_search", "to_read", "filed", "conflict", "found_by_one", "withdrawn",
          "resting", "blocked")
BLOCKED = ("no_first_party_host", "host_unclassed", "no_ladder", "login",
           "convention_missing", "earlier_verdict")

DISCOVERY = "discovery"
_OPEN = ("known", "candidate")


@dataclass(frozen=True)
class Placed:
    item: Item
    state: str  # one of STATES
    reason: str | None  # one of BLOCKED, on a "blocked" state only
    missing: tuple[str, ...]  # the ladder's rungs still to search, on "to_search" only


def _blocked(item: Item, reason: str) -> Placed:
    return Placed(item, "blocked", reason, ())


def place(item: Item, *, config: Config, locs: Sequence[Location],
          classified: Collection[str], lines: Sequence[dict], today: date) -> Placed:
    """The state of ``item``. ``locs`` are the lab's locations, unclassed hosts included;
    ``lines`` are the record's. The first rule that fits decides."""
    scope = config.facts.get(item.facet)
    if scope is None or not scope.searched or not scope.ladder:
        return _blocked(item, "no_ladder")
    if not locs:
        return _blocked(item, "no_first_party_host")
    if not classed(locs, frozenset(classified)):
        return _blocked(item, "host_unclassed")
    missing = tuple(rung for rung in scope.ladder
                    if not record.covered(lines, item.model, rung, today=today))
    if missing:
        return Placed(item, "to_search", None, missing)
    found = record.addresses(lines, item.model, (*scope.ladder, DISCOVERY), today=today)
    if any(entry["decision"] in _OPEN and entry["classed"] for entry in found):
        return Placed(item, "to_read", None, ())
    # A page on a host with no terms class is not requested: such a page found, or registered
    # as known, blocks the item until the host has a class.
    if any((entry["decision"] == "skipped" and entry["reason"] == "host_unclassed")
           or (entry["decision"] == "known" and not entry["classed"]) for entry in found):
        return _blocked(item, "host_unclassed")
    return Placed(item, "resting", None, ())
