"""The fill loop's states: the one place each work item stands (MODEL-645).

All eight states and six block reasons exist so the sets do not change when later steps
read pages; step 1 reaches ``to_search``, ``to_read``, ``resting`` and ``blocked``.
``place`` is pure: the day comes in as ``today``, and nothing it is given is written to.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from datetime import date

from decision.retention import is_classified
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


def stands(lines: Sequence[dict], model: str, rung: str, *, classified: frozenset[str],
           today: date) -> bool:
    """Whether ``model`` has a finished search for ``rung`` that stands: one no older than
    ``SEARCH_MAX_AGE_DAYS`` (``record.covered``) whose newest line holds no address skipped
    as ``host_unclassed`` on a host that has a terms class today. Such an address was never
    judged as a candidate, so its search is made again. Only the rung's own ``search_done``
    lines are read: an entry of the ``registered`` line never ends a search."""
    if not record.covered(lines, model, rung, today=today):
        return False
    own = [line for line in lines if line["step"] == "search_done"
           and line["model"] == model and line["rung"] == rung]
    return not any(entry["decision"] == "skipped" and entry["reason"] == "host_unclassed"
                   and is_classified(entry["host"], classified)
                   for entry in record.addresses(own, model, (rung,), today=today))


def place(item: Item, *, config: Config, locs: Sequence[Location],
          classified: frozenset[str], lines: Sequence[dict], today: date) -> Placed:
    """The state of ``item``. ``locs`` are the lab's locations, unclassed hosts included;
    ``classified`` are the hosts with a terms class today; ``lines`` are the record's. The
    first rule that fits decides."""
    scope = config.facts.get(item.facet)
    if scope is None or not scope.searched or not scope.ladder:
        return _blocked(item, "no_ladder")
    if not locs:
        return _blocked(item, "no_first_party_host")
    if not classed(locs, classified):
        return _blocked(item, "host_unclassed")
    missing = tuple(rung for rung in scope.ladder
                    if not stands(lines, item.model, rung, classified=classified, today=today))
    if missing:
        return Placed(item, "to_search", None, missing)
    found = record.addresses(lines, item.model, (*scope.ladder, DISCOVERY), today=today)
    # An open address is judged by today's terms register, by the rule the run used when it
    # wrote the line's ``classed`` flag; the flag says only what was true then.
    if any(entry["decision"] in _OPEN and is_classified(entry["host"], classified)
           for entry in found):
        return Placed(item, "to_read", None, ())
    # A page on a host with no terms class is not requested: such a page found, or registered
    # as known, blocks the item. A known or candidate one opens once its host has a class. A
    # skipped one was never judged as a candidate, so it blocks until its search is made
    # again: a ladder rung's search stops standing once the host has a class (rule 4 above),
    # and the run plans the discovery search again by the same rule.
    if any((entry["decision"] == "skipped" and entry["reason"] == "host_unclassed")
           or (entry["decision"] in _OPEN and not is_classified(entry["host"], classified))
           for entry in found):
        return _blocked(item, "host_unclassed")
    return Placed(item, "resting", None, ())
