"""The fill loop's work list: the lineup's searched facts served with no value (MODEL-645).

For each lineup model and each fact the config marks ``searched``, in this order:

1. the fact has a value: no item;
2. it does not apply to the model's class: no item;
3. the model's served ``model.class`` and the fact are a skip pair: no item;
4. the build holds it as listed (``HELD_LISTED``): no item;
5. its stored state is ``not_disclosed`` or ``unknown``: an item with that row;
6. its stored state is ``requires_contract``: no item;
7. no row is stored: an ``unknown`` item when the build rejected it because the card
   states ``unknown``; a ``rejected`` item with the build's reason when it has any other;
   else a ``none`` item.

States are read through ``decision.fact_state`` only.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

from decision.fact_state import does_not_apply, has_value, is_state
from decision.labs import lab_id_of
from decision.snapshot import HELD_LISTED
from scripts.fill_loop.build import Built
from scripts.fill_loop.config import Config

ROWS = ("not_disclosed", "unknown", "rejected", "none")


@dataclass(frozen=True)
class Item:
    model: str
    lab: str
    facet: str
    row: str  # one of ROWS
    reason: str | None  # the build's reason, on a "rejected" row only


def _stored(built: Built) -> dict[str, dict[str, tuple[Any, Any, list[str]]]]:
    """Lineup model id -> facet -> its stored (state, value, source ids). Offerings are left out."""
    lineup = built.audit.snapshot.content["lineup"]
    candidates = lineup["candidates"]
    out: dict[str, dict[str, tuple[Any, Any, list[str]]]] = {
        c["id"]: {} for c in candidates if c["kind"] == "model"}
    for facet, column in lineup["facets"].items():
        for r, state, value, sources in zip(column["row"], column["state"], column["value"],
                                            column["sources"], strict=True):
            row = out.get(candidates[r]["id"])
            if row is not None:
                row[facet] = (state, value, sources)
    return out


def _served_class(row: Mapping[str, tuple[Any, Any, list[str]]]) -> str | None:
    state, value, _sources = row.get("model.class", (None, None, []))
    return value if has_value(state) and isinstance(value, str) else None


def work_items(built: Built, config: Config) -> tuple[Item, ...]:
    """The lineup's (model, fact) pairs the loop works on, sorted by model, then fact."""
    searched = [facet for facet, scope in config.facts.items() if scope.searched]
    rejected = built.audit.rejected
    items: list[Item] = []
    for mid, row in _stored(built).items():
        lab, klass = lab_id_of(mid), _served_class(row)
        for facet in searched:
            state = row[facet][0] if facet in row else None
            if has_value(state) or does_not_apply(state):
                continue
            if (klass, facet) in config.skip:
                continue
            if rejected.get((mid, facet)) == HELD_LISTED:
                continue
            if facet in row:
                if is_state(state, "not_disclosed", "unknown"):
                    items.append(Item(mid, lab, facet, state, None))
                elif not is_state(state, "requires_contract"):
                    # Every fact state is decided above; a new one needs its own rule here.
                    raise ValueError(f"{facet}: a stored state the work list has no rule for")
                continue
            reason = rejected.get((mid, facet))
            if reason is None:
                items.append(Item(mid, lab, facet, "none", None))
            elif is_state(reason, "unknown"):
                # The build names an authored unknown by the state itself (decision/snapshot.py).
                items.append(Item(mid, lab, facet, "unknown", None))
            else:
                items.append(Item(mid, lab, facet, "rejected", reason))
    return tuple(sorted(items, key=lambda item: (item.model, item.facet)))


def cited_sources(built: Built, model: str) -> tuple[str, ...]:
    """The registered source ids any stored fact of the lineup model ``model`` cites, sorted."""
    row = _stored(built).get(model, {})
    return tuple(sorted({sid for _state, _value, sources in row.values() for sid in sources}))
