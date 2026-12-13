"""One bounded run of the fill loop (MODEL-645): the only place that spends.

A run takes the state directory's lock, reads the record and the balance, builds the private
data and places every work item, then searches each model's rungs in ``order`` until nothing
is left or a stop in ``record.STOPS`` holds. Before each search it reads the clock and the three
credit limits; the search's ``search_started`` line, charged ``SEARCH_CHARGE``, is in the
record before the search tool runs, so a run killed during a search is still charged and the
rung is searched again. The run ends with one ``run`` line.

What a person reads on stderr holds counts, limit names, type names, field names and line
numbers only: no model, lab, address or query.
"""

from __future__ import annotations

import dataclasses
import errno
import fcntl
import os
import secrets
import stat
import sys
import time
from collections.abc import Callable, Iterator, Mapping, Sequence
from contextlib import contextmanager, suppress
from dataclasses import dataclass
from datetime import UTC, date, datetime, timedelta
from itertools import zip_longest
from pathlib import Path

from decision.excluded import excluded_sources
from decision.model import Source
from decision.retention import canonical_host, is_classified
from scripts.fill_loop import record
from scripts.fill_loop.build import Built, private_build
from scripts.fill_loop.config import Config, load
from scripts.fill_loop.hosts import LAB_KINDS, Location, classed, judge, locations, query
from scripts.fill_loop.limits import (
    MAX_CREDITS_PER_MONTH,
    MAX_CREDITS_PER_RUN,
    MAX_RUN_SECONDS,
    MIN_BALANCE,
    SEARCH_CHARGE,
)
from scripts.fill_loop.search import Runner, SearchError, balance, cli_runner, search, sendable
from scripts.fill_loop.states import DISCOVERY, STATES, Placed, place, stands
from scripts.fill_loop.worklist import Item, cited_sources, work_items

LOCK = "fill-loop.lock"


class Busy(Exception):  # noqa: N818  (a state the command reports)
    """Another run holds the lock."""


class NeedsPerson(Exception):  # noqa: N818  (a state the command reports)
    """The run cannot go on without a person. The message is fixed text, counts and field
    names; ``summary`` is the run so far when searches may have been made."""

    def __init__(self, message: str, summary: Summary | None = None) -> None:
        super().__init__(message)
        self.summary = summary


@dataclass(frozen=True)
class Summary:
    run: str | None  # None when no run was made
    searches: int
    charged: int
    stopped: str | None  # one of record.STOPS
    items: Mapping[str, int]  # every name in STATES -> its count
    skipped: int = 0  # models whose search words could not be made; not a key of the line

    @classmethod
    def empty(cls) -> Summary:
        """No run was made: what the command prints when it searched nothing and wrote nothing."""
        return cls(None, 0, 0, None, {name: 0 for name in STATES})

    def line(self) -> dict:
        """The command's one JSON line."""
        return {"run": self.run, "searches": self.searches, "charged": self.charged,
                "stopped": self.stopped, "items": dict(self.items)}


def _left(balance_before: int, month_charged: int, charged: int) -> tuple[int, str | None]:
    """The credits left under the three limits after ``charged`` in this run, and the first
    limit, in order, that leaves less than one search."""
    limits = (("credits_run", MAX_CREDITS_PER_RUN - charged),
              ("credits_month", MAX_CREDITS_PER_MONTH - month_charged - charged),
              ("balance_floor", balance_before - MIN_BALANCE - charged))
    binding = next((name for name, left in limits if left < SEARCH_CHARGE), None)
    return max(0, min(left for _name, left in limits)), binding


def allowance(balance: int, month_charged: int) -> tuple[int, str | None]:
    """The credits this run may charge, and the limit that binds when that is under one search."""
    return _left(balance, month_charged, 0)


def order(placed: Sequence[Placed], *, config: Config, lines: Sequence[dict],
          classified: frozenset[str], today: date) -> tuple[tuple[str, tuple[str, ...]], ...]:
    """(model, rungs to search) for each model with an item ``to_search`` or a discovery search
    that does not stand (``states.stands``, by the hosts ``classified`` today). A model's rungs
    are the union of its items' ``missing`` in the order of ``config.rungs``, with discovery
    last. Labs take turns in id order; inside a lab, the model whose oldest rung to search was
    searched longest ago comes first, never-searched first, then by id."""
    rank = {rung: n for n, rung in enumerate(config.rungs)}
    lab_of: dict[str, str] = {}
    missing: dict[str, set[str]] = {}
    for p in placed:
        lab_of[p.item.model] = p.item.lab
        missing.setdefault(p.item.model, set()).update(p.missing)
    rungs: dict[str, tuple[str, ...]] = {}
    for model, wanted in missing.items():
        todo = sorted(wanted, key=rank.__getitem__)
        if not stands(lines, model, DISCOVERY, classified=classified, today=today):
            todo.append(DISCOVERY)
        if todo:
            rungs[model] = tuple(todo)
    last: dict[tuple[str, str], str] = {}
    for line in lines:
        if line["step"] == "search_started":
            key = (line["model"], line["rung"])
            last[key] = max(last.get(key, ""), line["at"])

    def oldest(model: str) -> tuple[bool, str, str]:
        times = [last.get((model, rung)) for rung in rungs[model]]
        if None in times:
            return (False, "", model)
        return (True, min(times), model)

    by_lab: dict[str, list[str]] = {}
    for model in sorted(rungs, key=oldest):
        by_lab.setdefault(lab_of[model], []).append(model)
    turns = zip_longest(*(by_lab[lab] for lab in sorted(by_lab)))
    return tuple((model, rungs[model]) for turn in turns for model in turn if model is not None)


@dataclass(frozen=True)
class _Data:
    """What the run keeps of the private build; nothing in it is written to."""
    config: Config
    items: tuple[Item, ...]
    locs: Mapping[str, tuple[Location, ...]]  # lab -> its locations, unclassed hosts included
    classified: frozenset[str]
    sources: Mapping[str, Source]
    names: Mapping[str, str]
    registered: Mapping[str, tuple[dict, ...]]  # model -> its registered line's entries


@dataclass(frozen=True)
class _Model:
    model: str
    locs: tuple[Location, ...]
    searches: tuple[tuple[str, str], ...]  # (rung, search words)
    registered: tuple[dict, ...]


def _registered(built: Built, model: str, lab: str) -> tuple[dict, ...]:
    """The model's cited sources the lab publishes as its own, each ``known``."""
    entries = []
    for sid in cited_sources(built, model):
        row = built.sources.get(sid)
        if row is None or row.publisher != lab or row.kind not in LAB_KINDS:
            continue
        address = str(row.url).split("#", 1)[0]
        try:
            host = canonical_host(address)
        except ValueError:
            continue
        if host is None or not record.plain_address(address):
            continue
        entries.append({"address": address, "host": host,
                        "classed": is_classified(host, built.classified),
                        "decision": "known", "reason": None, "source_id": sid})
    return tuple(entries)


def _prepare(engine: Path, data: Path, today: date) -> _Data:
    try:
        with private_build(engine, data, as_of=today) as built:
            config = load(engine, built.registry)
            items = work_items(built, config)
            labs = sorted({item.lab for item in items})
            lab_of = {item.model: item.lab for item in items}
            return _Data(
                config=config, items=items,
                locs={lab: locations(built.sources, lab, config) for lab in labs},
                classified=built.classified, sources=built.sources, names=dict(built.names),
                registered={model: _registered(built, model, lab)
                            for model, lab in lab_of.items()})
    except Exception as exc:
        raise NeedsPerson(f"the data does not build ({type(exc).__name__})") from None


def _place(prepared: _Data, lines: Sequence[dict], today: date) -> tuple[Placed, ...]:
    return tuple(place(item, config=prepared.config, locs=prepared.locs[item.lab],
                       classified=prepared.classified, lines=lines, today=today)
                 for item in prepared.items)


def _counts(placed: Sequence[Placed]) -> dict[str, int]:
    return {name: sum(p.state == name for p in placed) for name in STATES}


def _words(config: Config, rung: str, *, name: str, lab: str,
           locs: Sequence[Location]) -> tuple[str, bool]:
    """The search words of one rung, and whether their site terms leave out some of ``locs``
    (never for discovery). A query holds at most 500 characters, so a ladder rung with more
    site terms than fit keeps the leading locations, as many as fit and at least one."""
    if rung == DISCOVERY:
        return query(config.discovery, name=name, lab=lab, locs=None), False
    if not locs:
        raise ValueError("a site-limited search needs a classed location")
    template = config.rungs[rung].query
    full = query(template, name=name, lab=lab, locs=locs)
    for held in range(len(locs), 0, -1):
        words = full if held == len(locs) else query(template, name=name, lab=lab,
                                                      locs=locs[:held])
        if sendable(words):
            return words, held < len(locs)
    return full, False


def _plan(prepared: _Data, placed: Sequence[Placed], lines: Sequence[dict],
          today: date) -> tuple[tuple[_Model, ...], int, int]:
    """Each model's searches, in order, the count of models skipped because their search
    words could not be made, and the count of planned models with a rung whose site terms
    leave out some of the lab's classed locations. Every query is made here, before any
    search: a template that cannot be filled stops the run."""
    lab_of = {p.item.model: p.item.lab for p in placed}
    models, skipped, narrowed = [], 0, 0
    for model, rungs in order(placed, config=prepared.config, lines=lines,
                              classified=prepared.classified, today=today):
        lab = lab_of[model]
        locs = prepared.locs[lab]
        name = prepared.names.get(model) or model.split("/", 1)[-1]
        site = classed(locs, prepared.classified)
        try:
            made = [_words(prepared.config, rung, name=name, lab=lab, locs=site)
                    for rung in rungs]
        except (KeyError, IndexError):
            raise NeedsPerson("a search template cannot be filled") from None
        except ValueError:
            skipped += 1
            continue
        words = [w for w, _ in made]
        if not all(sendable(w) for w in words):
            skipped += 1
            continue
        narrowed += any(cut for _, cut in made)
        models.append(_Model(model, locs, tuple(zip(rungs, words, strict=True)),
                             prepared.registered.get(model, ())))
    return tuple(models), skipped, narrowed


def _charged(lines: Sequence[dict]) -> int:
    """The credits ``lines`` charged, by ``record.charged_in_month``'s rule, month by month."""
    months = {line["at"][:7] for line in lines if line["step"] == "search_started"}
    return sum(record.charged_in_month(lines, month) for month in months)


def _at(moment: datetime) -> str:
    return moment.astimezone(UTC).strftime("%Y-%m-%dT%H:%M:%SZ")


def _utc_now() -> datetime:
    return datetime.now(UTC)


def _own_directory(state_dir: Path) -> int:
    """``state_dir``, opened once as a directory without following a symbolic link, and made
    0700 first when it is absent. Its type, owner and mode are checked on that descriptor, so
    the directory checked is the one the lock is made in, whatever the path names later.
    Raises ``NeedsPerson`` when it is a symbolic link, is not a directory, is not the caller's
    or may be written by group or others: another user could then hold the lock or replace
    the lock file."""
    if not os.path.lexists(state_dir):
        state_dir.parent.mkdir(parents=True, exist_ok=True)
        with suppress(FileExistsError):
            state_dir.mkdir(mode=0o700)
    try:
        directory = os.open(state_dir,
                            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW | os.O_CLOEXEC)
    except OSError as err:
        # Linux gives ENOTDIR for a symbolic link opened with O_DIRECTORY and O_NOFOLLOW.
        if os.path.islink(state_dir) or err.errno == errno.ELOOP:
            raise NeedsPerson("the state directory is a symbolic link") from None
        if err.errno == errno.ENOTDIR:
            raise NeedsPerson("the state directory is not a directory") from None
        raise
    try:
        found = os.fstat(directory)
        if not stat.S_ISDIR(found.st_mode):
            raise NeedsPerson("the state directory is not a directory")
        if found.st_uid != os.geteuid():
            raise NeedsPerson("the state directory is not owned by this user")
        if found.st_mode & 0o022:
            raise NeedsPerson("the state directory may be written by group or others")
    except BaseException:
        os.close(directory)
        raise
    return directory


@contextmanager
def _lock(state_dir: Path) -> Iterator[None]:
    """A non-blocking ``flock`` on the lock file in the directory ``_own_directory`` opened
    and checked. The file is opened relative to that descriptor, without following a symbolic
    link, and created 0600. Both descriptors are closed on exec, so no child holds them."""
    directory = _own_directory(state_dir)
    try:
        try:
            fd = os.open(LOCK, os.O_RDWR | os.O_CREAT | os.O_CLOEXEC | os.O_NOFOLLOW, 0o600,
                         dir_fd=directory)
        except OSError as err:
            if err.errno == errno.ELOOP:
                raise NeedsPerson("the lock file is a symbolic link") from None
            raise
        try:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                raise Busy("another run holds the lock") from None
            yield
        finally:
            os.close(fd)
    finally:
        os.close(directory)


def say(text: str) -> None:
    """One line for a person on stderr. It never raises: a stderr that cannot be written must
    not turn a charged run into one that reports nothing."""
    with suppress(Exception):
        print(f"fill loop: {text}", file=sys.stderr)


def run_once(engine: Path, data: Path, state_dir: Path, *,
             clock: Callable[[], float] = time.monotonic,
             now: Callable[[], datetime] = _utc_now,
             runner: Runner = cli_runner, dry_run: bool = False) -> Summary:
    """One bounded run. The wall clock ``now()`` is read once, at the start: the day and the
    credit month are its UTC date, and each line's ``at`` is that start plus the time elapsed
    on the monotonic ``clock`` since the start, so a wall clock that jumps either way cannot
    date a charge in another month. With ``dry_run`` nothing is searched, no runner is called
    and nothing is written."""
    start = clock()
    begun = now().astimezone(UTC)
    today, month = begun.date(), begun.strftime("%Y-%m")
    run = secrets.token_hex(8)
    data = Path(data).resolve()
    if Path(state_dir).is_symlink():
        raise NeedsPerson("the state directory is a symbolic link")
    state_dir = Path(state_dir).resolve()
    if state_dir.is_relative_to(data):
        raise NeedsPerson("the state directory is inside the data directory")
    with _lock(state_dir):
        try:
            lines = record.read(data)
        except record.RecordError as err:
            raise NeedsPerson(f"the record cannot be read: {err}") from None
        if not lines and not (data / record.FILE).exists():
            say("no record file: the month's charge starts at 0")
        balance_before = 0
        if not dry_run:
            try:
                balance_before = balance(runner)
            except SearchError as err:
                raise NeedsPerson(f"the balance cannot be read ({err.kind})") from None
        prepared = _prepare(engine, data, today)
        placed = _place(prepared, lines, today)
        models, skipped, narrowed = _plan(prepared, placed, lines, today)
        if skipped:
            say(f"{skipped} models skipped: their search words could not be made")
        if narrowed:
            say(f"{narrowed} models searched with fewer site terms than their lab has "
                "classed locations")
        if dry_run:
            planned = sum(len(m.searches) for m in models)
            say(f"dry run: {planned} searches planned for {len(models)} models; "
                 "nothing searched")
            return Summary(run, 0, 0, None, _counts(placed), skipped)

        month_charged = record.charged_in_month(lines, month)
        written: list[dict] = []
        searches, stopped, n = 0, None, 0
        # The search whose started line is written and whose end is not, what the tool
        # reported for it once it returned, and the failure kind its closing line would carry.
        open_search: dict | None = None
        reported: int | None = None
        failure = "output"

        def append(step: str, **fields: object) -> None:
            at = begun + timedelta(seconds=clock() - start)
            line = {"schema": 1, "step": step, "at": _at(at), "run": run, **fields}
            record.append(data, line)
            written.append(line)

        def items_now() -> dict[str, int]:
            return _counts(_place(prepared, (*lines, *written), today))

        try:
            for m in models:
                if stopped:
                    break
                # The checks made before a search, made before the registered line too: a run
                # that no limit lets search writes no registered line.
                if clock() - start >= MAX_RUN_SECONDS:
                    stopped = "time"
                    break
                stopped = _left(balance_before, month_charged, _charged(written))[1]
                if stopped:
                    break
                if not record.covered(lines, m.model, "registered", today=today):
                    try:
                        append("registered", model=m.model, addresses=list(m.registered))
                    except record.RecordError:
                        skipped += 1
                        say("1 model skipped: its registered line was refused")
                        continue
                for rung, words in m.searches:
                    if clock() - start >= MAX_RUN_SECONDS:
                        stopped = "time"
                        break
                    stopped = _left(balance_before, month_charged, _charged(written))[1]
                    if stopped:
                        break
                    n += 1
                    common = {"search": f"{run}-{n}", "model": m.model, "rung": rung}
                    append("search_started", **common, query=words, charged=SEARCH_CHARGE)
                    searches += 1
                    open_search, reported, failure = common, None, "output"
                    try:
                        found = search(words, runner)
                    except SearchError as err:
                        reported, failure = err.credits, err.kind
                        append("search_failed", **common, failure=failure, credits=reported)
                        open_search, stopped = None, "search_failed"
                        break
                    reported = found.credits
                    verdicts = judge(found.addresses, locs=m.locs, sources=prepared.sources,
                                     classified=prepared.classified, config=prepared.config,
                                     guard=excluded_sources())
                    credits = SEARCH_CHARGE if found.credits is None else found.credits
                    try:
                        append("search_done", **common,
                               addresses=[dataclasses.asdict(v) for v in verdicts],
                               dropped=found.dropped, credits=credits)
                    except record.RecordError:
                        # The record refuses the end: the search ends as failed, holding what
                        # the tool reported.
                        append("search_failed", **common, failure="output", credits=reported)
                        open_search, stopped = None, "search_failed"
                        break
                    open_search = None
            try:
                balance_after = balance(runner)
            except SearchError:
                balance_after = None
            charged = _charged(written)
            items = items_now()
            append("run", balance_before=balance_before, balance_after=balance_after,
                   charged=charged, searches=searches, stopped=stopped, items=items)
        except BaseException as exc:  # noqa: BLE001  (an interrupt is recorded like an error)
            # Whatever failed, an interrupt included, the search in flight is closed with what
            # the tool reported and the run line is tried, so the record and the summary hold
            # the charge. A second interrupt meanwhile leaves here as itself.
            unclosed = 0
            if open_search is not None:
                try:
                    append("search_failed", **open_search, failure=failure, credits=reported)
                except Exception:
                    # Only its started line is in the record: the summary still counts what
                    # the tool reported for it.
                    unclosed = max((reported or 0) - SEARCH_CHARGE, 0)
            try:
                so_far_items = items_now()
            except Exception:
                so_far_items = {name: 0 for name in STATES}
            so_far = Summary(run, searches, _charged(written) + unclosed, "error",
                             so_far_items, skipped)
            if not written or written[-1]["step"] != "run":
                with suppress(Exception):
                    append("run", balance_before=balance_before, balance_after=None,
                           charged=so_far.charged, searches=searches, stopped="error",
                           items=so_far_items)
            if not isinstance(exc, Exception):
                message = f"interrupted ({type(exc).__name__})"
            elif isinstance(exc, (record.RecordError, OSError)):
                message = "the record cannot be written"
            else:
                message = f"unexpected {type(exc).__name__}"
            raise NeedsPerson(message, so_far) from None
        say(f"{searches} searches, {charged} credits charged, "
             f"stopped: {stopped or 'no'}")
        return Summary(run, searches, charged, stopped, items, skipped)
