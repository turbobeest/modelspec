"""The fill loop's one contact with the outside world (MODEL-645): the Firecrawl CLI, run as a child
process for a web search and for the credit balance, and nothing else.

What leaves this module is a plain address, a count or a credit figure. A result's title,
description, excerpt and tools are never kept, and the child's stderr and any output that does
not parse are never read into a message: ``SearchError`` carries its kind and no other text.
"""

from __future__ import annotations

import json
import math
import os
import shutil
import signal
import subprocess
import tempfile
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass

from scripts.fill_loop.limits import SEARCH_RESULTS, SEARCH_TIMEOUT_SECONDS
from scripts.fill_loop.record import FAILURES, one_line_query, plain_address

__all__ = ["CHILD_ENV", "Found", "Runner", "SearchError", "balance", "child_env", "cli_runner",
           "plain_address", "search", "sendable"]

# argv, env, timeout -> exit, stdout
Runner = Callable[[Sequence[str], Mapping[str, str], int], tuple[int, bytes]]

# A search of 8 results is a few kilobytes; more than this is not one.
MAX_OUTPUT_BYTES = 4 * 1024 * 1024
# The only variables the child gets from the caller. No proxy or certificate variable: a proxy
# address can hold a password; a host that needs one changes this in a reviewed change.
CHILD_ENV = ("PATH", "HOME", "LANG", "LC_ALL", "LC_CTYPE", "TZ", "TMPDIR", "XDG_CONFIG_HOME",
             "XDG_DATA_HOME", "XDG_CACHE_HOME")


class SearchError(Exception):
    """A search or balance read that failed. ``kind`` is one of ``record.FAILURES``; the
    message is the kind. ``credits`` is the count the tool reported in a body it returned and
    that could not be used, or None."""

    def __init__(self, kind: str, credits: object = None) -> None:
        if kind not in FAILURES:
            raise ValueError("not a failure kind")
        super().__init__(kind)
        self.kind = kind
        self.credits = _credits(credits)


@dataclass(frozen=True)
class Found:
    addresses: tuple[str, ...]
    dropped: int  # results whose address field was not a plain address, or was no field at all
    credits: int | None  # the CLI's own count of credits this search used, when it gave one


def child_env(environ: Mapping[str, str]) -> dict[str, str]:
    """The child's environment: the caller's values of ``CHILD_ENV`` that are set, and nothing
    else, so no vendor key (the CLI's stored login serves) and no other credential."""
    env = {key: environ[key] for key in CHILD_ENV if key in environ}
    env["FIRECRAWL_NO_ENDPOINT_FEEDBACK"] = "1"
    return env


def cli_runner(argv: Sequence[str], env: Mapping[str, str], timeout: int) -> tuple[int, bytes]:
    """Run ``argv`` with ``env`` (its PATH finds the tool) in a fresh temporary directory that
    is removed afterwards, stdout in memory and stderr discarded. A child that outlives
    ``timeout``, and anything it started, is killed."""
    tool = shutil.which(argv[0], path=env.get("PATH", ""))
    if tool is None:
        raise SearchError("missing")
    with tempfile.TemporaryDirectory(prefix="fill-loop-") as workdir:
        # SearchError is raised outside every except block: inside one, the caught exception
        # would stay on __context__, and a TimeoutExpired holds the partial stdout.
        child = None
        try:
            child = subprocess.Popen([tool, *argv[1:]], env=dict(env), cwd=workdir,
                                     stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                     stderr=subprocess.DEVNULL, start_new_session=True)
        except OSError:
            pass
        if child is None:
            raise SearchError("missing")
        timed_out = False
        stdout = b""
        try:
            stdout, _ = child.communicate(timeout=timeout)
        except subprocess.TimeoutExpired:
            timed_out = True
        _kill_group(child)
        if timed_out:
            raise SearchError("timeout")
    if len(stdout) > MAX_OUTPUT_BYTES:
        raise SearchError("output")
    return child.returncode, stdout


def _kill_group(child: subprocess.Popen) -> None:
    try:
        os.killpg(child.pid, signal.SIGKILL)
    except OSError:
        pass
    child.kill()
    child.wait()
    if child.stdout is not None:
        child.stdout.close()


def _run(runner: Runner, argv: list[str], timeout: int) -> object:
    """The parsed JSON the CLI printed. Raises ``SearchError`` for anything else, saying
    nothing of the output."""
    code, stdout = runner(argv, child_env(os.environ), timeout)
    if code != 0:
        raise SearchError("exit")
    if not isinstance(stdout, bytes) or len(stdout) > MAX_OUTPUT_BYTES:
        raise SearchError("output")
    try:
        return json.loads(stdout.decode("utf-8"))
    except (ValueError, RecursionError):
        pass  # raised below: the exception holds the whole output and must not become a __context__
    raise SearchError("output")


def _is_count(value: object) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


def _credits(value: object) -> int | None:
    """The CLI's credit figure as a whole count: a finite number of zero or more, rounded up;
    None for anything else (a boolean, a negative, NaN, infinity, text)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    if isinstance(value, int):
        return value if value >= 0 else None
    return math.ceil(value) if math.isfinite(value) and value >= 0 else None


def balance(runner: Runner = cli_runner) -> int:
    """The credits the account has left."""
    body = _run(runner, ["firecrawl", "credit-usage", "--json"], SEARCH_TIMEOUT_SECONDS)
    data = body.get("data") if isinstance(body, dict) else None
    remaining = data.get("remainingCredits") if isinstance(data, dict) else None
    if not _is_count(remaining):
        raise SearchError("output")
    return remaining


def sendable(query: object) -> bool:
    """Whether ``search`` sends ``query``: a plain one-line query of 1 to 500 characters
    that the CLI cannot read as an option."""
    return one_line_query(query) and not query.startswith("-")


def search(query: str, runner: Runner = cli_runner) -> Found:
    """Search the web for ``query``. Raises ``ValueError`` for a query ``sendable`` refuses
    (nothing is run and nothing is charged) and ``SearchError`` for a failed search."""
    if not sendable(query):
        raise ValueError("not a plain one-line query of 1 to 500 characters")
    argv = ["firecrawl", "search", query, "--limit", str(SEARCH_RESULTS), "--json",
            "--no-domain-tools"]
    body = _run(runner, argv, SEARCH_TIMEOUT_SECONDS)
    data = body.get("data") if isinstance(body, dict) else None
    web = data.get("web") if isinstance(data, dict) else None
    if not isinstance(web, list):
        raise SearchError("output", credits=body.get("creditsUsed") if isinstance(body, dict)
                          else None)
    addresses: list[str] = []
    dropped = 0
    for result in web[:SEARCH_RESULTS]:
        address = result.get("url") if isinstance(result, dict) else None
        if isinstance(address, str):
            # A fragment never names another page, and a text fragment is page text.
            address = address.split("#", 1)[0]
        if not plain_address(address):
            dropped += 1
        elif address not in addresses:
            addresses.append(address)
    return Found(tuple(addresses), dropped, _credits(body.get("creditsUsed")))
