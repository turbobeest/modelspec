"""Terminal-Bench board version check and projector."""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Any

from scripts import model_160_evidence as readers
from ..constants import TBENCH_NAME, TBENCH_TITLE
from ..transport import BoardVersionMismatch

def _check_tbench_board(payload: str, expected_name: str, expected_title: str
                        ) -> tuple[int, int, Mapping[str, Any]]:
    """The binding rule: the page holds exactly one ``"leaderboard"`` object, it
    carries the expected name (and title when it has one), and the projected rows
    are the single ``"rows"`` list that is a direct key of the same enclosing
    object as that leaderboard (on the real page, ``state.data`` holds both).

    Returns the enclosing object's span and value; raises ``BoardVersionMismatch``
    for no leaderboard, several, a wrong name or title, or no enclosing object.
    """
    expected = f"name {expected_name} (title {expected_title})"
    decoder = json.JSONDecoder()
    found: list[tuple[Mapping[str, Any], int, int, int]] = []
    position = 0
    while True:
        try:
            key = payload.index('"leaderboard":', position)
        except ValueError:
            break
        start = key + len('"leaderboard":')
        value, end = decoder.raw_decode(payload, start)
        if isinstance(value, Mapping):
            found.append((value, key, start, end))
        position = start
    if len(found) != 1:
        raise BoardVersionMismatch(
            expected, f"{len(found)} leaderboard objects" if found else "no leaderboard object")
    board, key, _, end = found[0]
    if board.get("name") != expected_name or board.get("title", expected_title) != expected_title:
        raise BoardVersionMismatch(
            expected, f"name {board.get('name')!r} (title {board.get('title')!r})")
    open_at = payload.rfind("{", 0, key + 1)
    while open_at >= 0:
        try:
            parent, parent_end = decoder.raw_decode(payload, open_at)
        except ValueError:
            parent = None
        if isinstance(parent, Mapping) and parent_end >= end and parent.get("leaderboard") == board:
            return open_at, parent_end, parent
        open_at = payload.rfind("{", 0, open_at)
    raise BoardVersionMismatch(expected, "no object enclosing the leaderboard")


def _project_tbench(html: str, *, url: str, page_ref: str, observed_at: str,
                    expected_name: str = TBENCH_NAME,
                    expected_title: str = TBENCH_TITLE) -> bytes:
    payload = readers._rsc_payload(html)
    parent_start, parent_end, parent = _check_tbench_board(payload, expected_name, expected_title)
    lists: list[list[dict[str, Any]]] = []
    position = 0
    while True:
        try:
            start = payload.index('"rows":', position) + len('"rows":')
        except ValueError:
            break
        value, _ = json.JSONDecoder().raw_decode(payload, start)
        if (isinstance(value, list) and value and isinstance(value[0], Mapping)
                and {"metadata", "metrics"} <= set(value[0])):
            if not (parent_start <= start < parent_end and parent.get("rows") == value):
                raise BoardVersionMismatch(
                    f"rows in the object that holds the board named {expected_name}",
                    "rows elsewhere")
            lists.append(value)
        position = start + 1
    if len(lists) != 1:
        raise BoardVersionMismatch(
            f"one row list beside the board named {expected_name}", f"{len(lists)} row lists")
    # Rows belong to the identity by id too: when the identity has an ``id``, every
    # row must carry a ``leaderboard_id`` equal to it. A row with none is a mismatch
    # (all rows on the live page carry it).
    board_id = parent["leaderboard"].get("id")
    if board_id is not None:
        for entry in lists[0]:
            if entry.get("leaderboard_id") != board_id:
                raise BoardVersionMismatch(
                    f"every row with leaderboard_id {board_id!r}",
                    f"a row with leaderboard_id {entry.get('leaderboard_id')!r}")
    rows = []
    for entry in lists[0]:
        metadata, metrics = entry["metadata"], entry["metrics"]
        rows.append({
            "model": (metadata["model_display"]["label"]
                      if isinstance(metadata.get("model_display"), Mapping)
                      else metadata["model_display"]),
            "reasoning_effort": metadata.get("reasoning_effort"),
            "agent": ((metadata.get("agent_display") or {}).get("label")
                      if isinstance(metadata.get("agent_display"), Mapping)
                      else metadata.get("agent_display")),
            "accuracy": metrics["accuracy"],
            "date": metadata.get("date"),
        })
    return readers.document(rows, url=url, page_ref=page_ref, read_date=observed_at,
                            note="dehydrated leaderboard query: metadata and metrics")
