"""The fill loop's weekly page (MODEL-645): a Markdown text a person reads once a week.

``digest`` computes the items, the labs' locations and the states itself, with the work list,
the hosts and the states, from the build, the config and the record's lines. It is pure: the
day comes in as ``today``, and it reads no clock, file or environment and writes nothing.
Every section gives its count, then its list, and appears with a count of 0 when it has
nothing to list.

The page names models and hosts, so it is private: the command writes it to a 0600 file
outside the engine and the data. It never states a search result's title or text, which the
record does not hold; a host from the record is printed only when ``https://<host>/`` is a
plain address, and the others are counted.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from datetime import date, timedelta

from decision.labs import lab_id_of
from decision.retention import is_classified
from scripts.fill_loop import record
from scripts.fill_loop.build import Built
from scripts.fill_loop.config import Config
from scripts.fill_loop.hosts import Location, classed, locations, unruled_hosts, unruled_prefixes
from scripts.fill_loop.limits import MAX_CREDITS_PER_MONTH
from scripts.fill_loop.states import BLOCKED, DISCOVERY, STATES, Placed, place
from scripts.fill_loop.worklist import work_items

# The facet ``decision/snapshot.py`` gives the gap of a lineup id that has no card.
NO_CARD = "(model)"
# The runs the page counts: those whose first line falls in the eight days to ``today``, so
# that pages a week apart share a day.
RUN_DAYS = 8
ERROR = "error"  # the one value of ``record.STOPS`` the page names runs by
NO_RUN_LINE = "no run line (the run was killed, or was still going when this page was written)"
_LISTED = ("resting", "blocked")
_ENDS = ("search_done", "search_failed")


def _plural(count: int, word: str, words: str | None = None) -> str:
    return f"{count} {word if count == 1 else words or word + 's'}"


def _one_line(value: object) -> str:
    """``value`` as text on one line: control characters and runs of space become one space."""
    return " ".join("".join(ch if ch.isprintable() else " " for ch in str(value)).split())


def _block(head: str, rows) -> list[str]:
    """A heading or label line, then its list after a blank line when it has one."""
    rows = list(rows)
    return [head, "", *rows] if rows else [head]


def _shown(host: str) -> bool:
    return record.plain_address(f"https://{host}/")


def _locs(built: Built, config: Config, labs) -> dict[str, tuple[Location, ...]]:
    return {lab: locations(built.sources, lab, config) for lab in sorted(set(labs))}


def placed_items(built: Built, config: Config, lines: Sequence[dict], *,
                 today: date) -> tuple[Placed, ...]:
    """Every work item and its state, in the work list's order."""
    items = work_items(built, config)
    locs = _locs(built, config, (item.lab for item in items))
    return tuple(place(item, config=config, locs=locs[item.lab], classified=built.classified,
                       lines=lines, today=today) for item in items)


def _items(placed: Sequence[Placed]) -> list[str]:
    out = _block(f"## Items by state: {len(placed)}",
                 (f"- {name}: {sum(p.state == name for p in placed)}" for name in STATES))
    for state in _LISTED:
        group = [p for p in placed if p.state == state]
        out += ["", *_block(f"### {state}: {len(group)}", map(_item_line, group))]
    return out


def _item_line(p: Placed) -> str:
    why = f" ({_one_line(p.item.reason)})" if p.item.reason is not None else ""
    block = f"; {p.reason}" if p.reason is not None else ""
    return f"- {_one_line(p.item.model)} {_one_line(p.item.facet)}: row {p.item.row}{why}{block}"


def _blocked(placed: Sequence[Placed]) -> list[str]:
    blocked = [p for p in placed if p.state == "blocked"]
    return _block(f"## Blocked items by reason: {len(blocked)}",
                  (f"- {reason}: {sum(p.reason == reason for p in blocked)}" for reason in BLOCKED))


def _no_card(built: Built) -> list[str]:
    ids = sorted({gap.model for gap in built.audit.gaps if gap.facet == NO_CARD})
    return _block(f"## Lineup ids with no card: {len(ids)}", (f"- {_one_line(mid)}" for mid in ids))


def _no_page(placed: Sequence[Placed], locs: Mapping[str, Sequence[Location]]) -> list[str]:
    labs = [lab for lab in locs if not locs[lab]]
    return _block(f"## Labs with no first-party page registered: {len(labs)}",
                  (f"- {_one_line(lab)}: {_plural(sum(p.item.lab == lab for p in placed), 'item')}"
                   for lab in labs))


def _where(built: Built, config: Config, locs: Mapping[str, Sequence[Location]]) -> list[str]:
    rows = []
    for lab, held in locs.items():
        shown = "; ".join(
            f"{loc.host}{loc.prefix} "
            f"({'classed' if classed((loc,), built.classified) else 'no terms class'})"
            for loc in held)
        rows.append(f"- {_one_line(lab)}: {shown or 'no location'}")
    hosts = unruled_hosts(built.sources, config)
    prefixes = unruled_prefixes(built.sources, config)
    return [*_block(f"## Where each lab publishes: {_plural(len(locs), 'lab')}", rows), "",
            *_block(f"Shared hosts that need a rule: {len(hosts)}",
                    (f"- {host}" for host in hosts)), "",
            *_block(f"Shared-host prefixes more than one lab gives: {len(prefixes)}",
                    (f"- {loc.host}{loc.prefix}" for loc in prefixes))]


def _new_hosts(built: Built, config: Config, lines: Sequence[dict]) -> list[str]:
    """Hosts the record's searches judged ``new_host`` for a lab's model, less those that are
    now a host of one of the lab's locations: unclassed first, then by models, then by name."""
    found: dict[tuple[str, str], set[str]] = {}
    hidden = 0
    for line in lines:
        if line["step"] != "search_done":
            continue
        for entry in line["addresses"]:
            if entry["decision"] == "skipped" and entry["reason"] == "new_host":
                if not _shown(entry["host"]):
                    hidden += 1
                    continue
                key = (lab_id_of(line["model"]), entry["host"])
                found.setdefault(key, set()).add(line["model"])
    locs = _locs(built, config, (lab for lab, _host in found))
    kept = [(lab, host, len(models)) for (lab, host), models in found.items()
            if host not in {loc.host for loc in locs[lab]}]
    kept.sort(key=lambda row: (is_classified(row[1], built.classified), -row[2], row[1], row[0]))
    rows = [f"- {host} for {_one_line(lab)}: "
            f"{'classed' if is_classified(host, built.classified) else 'no terms class'}, "
            f"{_plural(models, 'model')}" for lab, host, models in kept]
    return [*_block(f"## Hosts found for a lab and not registered for it: {len(kept)}", rows),
            "", f"Addresses whose host is not shown (not a plain address): {hidden}"]


def _candidates(placed: Sequence[Placed], config: Config, built: Built, lines: Sequence[dict],
                today: date) -> list[str]:
    facts = [scope for scope in config.facts.values() if scope.searched]
    rows = []
    for scope in facts:
        with_candidate, new, known = 0, set(), set()
        for p in placed:
            if p.item.facet != scope.facet:
                continue
            entries = record.addresses(lines, p.item.model, (*scope.ladder, DISCOVERY),
                                       today=today)
            ours = {e["address"] for e in entries if e["decision"] == "candidate"}
            with_candidate += bool(ours)
            new |= ours
            known |= {e["address"] for e in entries
                      if e["decision"] == "known" and is_classified(e["host"], built.classified)}
        rows.append(f"- {_one_line(scope.facet)}: "
                    f"{_plural(with_candidate, 'item')} with a new candidate, "
                    f"{_plural(len(new), 'new address', 'new addresses')}, "
                    f"{_plural(len(known), 'known address', 'known addresses')}")
    return _block(f"## Candidates by fact: {_plural(len(facts), 'fact')}", rows)


def _first_pass(placed: Sequence[Placed], config: Config, built: Built,
                locs: Mapping[str, Sequence[Location]], lines: Sequence[dict]) -> list[str]:
    """Each model's search steps as a run plans them: the ladders of its facts when its lab
    has a classed location, and the discovery search. A step is done once any search of it
    has ended in a ``search_done`` line."""
    steps: dict[str, set[str]] = {}
    lab_of: dict[str, str] = {}
    for p in placed:
        model = p.item.model
        lab_of[model] = p.item.lab
        wanted = steps.setdefault(model, {DISCOVERY})
        scope = config.facts.get(p.item.facet)
        if scope is not None and scope.searched and classed(locs[p.item.lab], built.classified):
            wanted.update(scope.ladder)
    searched = {(line["model"], line["rung"]) for line in lines if line["step"] == "search_done"}
    by_lab: dict[str, list[int]] = {}
    for model, wanted in steps.items():
        tally = by_lab.setdefault(lab_of[model], [0, 0])
        tally[0] += sum((model, rung) in searched for rung in wanted)
        tally[1] += len(wanted)
    done = sum(tally[0] for tally in by_lab.values())
    total = sum(tally[1] for tally in by_lab.values())
    return _block(f"## The first pass: {done} of {total} search steps done",
                  (f"- {_one_line(lab)}: {by_lab[lab][0]} of {by_lab[lab][1]}"
                   for lab in sorted(by_lab)))


def _newest_run(lines: Sequence[dict]) -> dict | None:
    """The last ``run`` line in the record's order."""
    ended = [line for line in lines if line["step"] == "run"]
    return ended[-1] if ended else None


def _credits(lines: Sequence[dict], today: date) -> list[str]:
    """The month's charge by ``record.charged_in_month``; the searches of the month whose
    reported credits (``record.reported``) differ from their charge; and those with no closing
    line, counted at their charge."""
    month = today.strftime("%Y-%m")
    reported = record.reported(lines)
    closed = {(line["run"], line["search"]) for line in lines if line["step"] in _ENDS}
    differ, difference, cut_off, cut_off_charged = 0, 0, 0, 0
    for line in lines:
        if line["step"] != "search_started" or not line["at"].startswith(f"{month}-"):
            continue
        key = (line["run"], line["search"])
        if key not in closed:
            cut_off += 1
            cut_off_charged += line["charged"]
        elif key in reported and reported[key] != line["charged"]:
            differ += 1
            difference += reported[key] - line["charged"]
    final: dict[str, dict] = {}  # each run id by its last ``run`` line in the record
    for line in lines:
        if line["step"] == "run":
            final[line["run"]] = line
    compared = [r for r in final.values()
                if r["at"].startswith(f"{month}-") and r["balance_after"] is not None]
    moved = [r["balance_before"] - r["balance_after"] - r["charged"] for r in compared]
    moved = [d for d in moved if d]
    last = _newest_run(lines)
    if last is None:
        balance = "none read yet"
    elif last["balance_after"] is None:
        balance = f"{last['balance_before']} (read before the run)"
    else:
        balance = str(last["balance_after"])
    return [f"## Credits charged in {month}: {record.charged_in_month(lines, month)} "
            f"of {MAX_CREDITS_PER_MONTH}", "",
            f"- last balance: {balance}",
            f"- searches whose reported credits differ from their charge: {differ}, "
            f"difference {f'{difference:+d}' if difference else '0'}",
            f"- searches cut off before their end: {cut_off}, counted at "
            f"{_plural(cut_off_charged, 'credit')}",
            f"- runs whose balance moved by other than their charge: {len(moved)} of "
            f"{len(compared)} compared, difference {f'{sum(moved):+d}' if sum(moved) else '0'}"]


def _runs(lines: Sequence[dict], today: date) -> list[str]:
    """Every run id with a line in the record, in the order of its first line there: a run
    starts at that line, whatever its ``at``, and the window, the ``RUN_DAYS`` days to
    ``today``, holds the runs that start in it. A run with no ``run`` line was killed, or was
    still going when the page was written."""
    first: dict[str, str] = {}
    ended: dict[str, dict] = {}
    searches: dict[str, set[str]] = {}
    for line in lines:
        run = line["run"]
        first.setdefault(run, line["at"])
        if line["step"] == "run":
            ended[run] = line
        elif line["step"] == "search_started":
            searches.setdefault(run, set()).add(line["search"])
    since = today - timedelta(days=RUN_DAYS - 1)
    week = [run for run, at in first.items() if since <= date.fromisoformat(at[:10]) <= today]
    stops = [ended[run]["stopped"] for run in week if run in ended]
    unended = [run for run in week if run not in ended]
    dated = {line["at"][:10] for line in lines}
    missing = [] if not dated else [
        day.isoformat() for day in (today - timedelta(days=n) for n in range(RUN_DAYS - 1, 0, -1))
        if day.isoformat() >= min(dated) and day.isoformat() not in dated]

    def named(runs: Sequence[str]) -> str:
        return ", ".join(f"{run} ({first[run]})" for run in runs) or "none"

    out = [f"## Runs in the {RUN_DAYS} days to {today.isoformat()}: {len(week)}", "",
           f"- finished with nothing left to do: {sum(stop is None for stop in stops)}",
           *(f"- stopped by {stop}: {stops.count(stop)}" for stop in record.STOPS),
           f"- ended without a run line: {len(unended)}",
           f"- days with no run in the record: {len(missing)}",
           "", f"Runs that ended on an error: "
               f"{named([run for run in week if run in ended and ended[run]['stopped'] == ERROR])}",
           f"Runs that ended without a run line: {named(unended)}",
           f"Days with no run in the record: {', '.join(missing) or 'none'}", ""]
    if not first:
        return [*out, "Nothing has run yet."]
    last = next(reversed(first))
    if last in ended:
        count = ended[last]["searches"]
        stopped = ("finished" if ended[last]["stopped"] is None
                   else f"stopped by {ended[last]['stopped']}")
    else:
        count, stopped = len(searches.get(last, ())), NO_RUN_LINE
    return [*out, f"The last run: {last}, started {first[last]}, "
                  f"{_plural(count, 'search', 'searches')}, {stopped}"]


def digest(built: Built, config: Config, lines: Sequence[dict], *, today: date) -> str:
    """The weekly page, in Markdown, for the day ``today``."""
    placed = placed_items(built, config, lines, today=today)
    locs = _locs(built, config, (p.item.lab for p in placed))
    sections = [
        [f"# Fill loop: the week to {today.isoformat()}", "",
         "Private: this page names models and hosts. It is never written to a repository."],
        _items(placed),
        _blocked(placed),
        _no_card(built),
        _no_page(placed, locs),
        _new_hosts(built, config, lines),
        _where(built, config, locs),
        _candidates(placed, config, built, lines, today),
        _first_pass(placed, config, built, locs, lines),
        _credits(lines, today),
        _runs(lines, today),
    ]
    return "\n\n".join("\n".join(rows) for rows in sections) + "\n"
