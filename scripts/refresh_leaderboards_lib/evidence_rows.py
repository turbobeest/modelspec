"""Evidence claim construction, row templates, and card selection."""

from __future__ import annotations

import re
import urllib.request
from collections.abc import Iterable, Mapping, Sequence
from datetime import date
from pathlib import Path
from typing import Any

import yaml

from decision import verify
from decision.credit import credit_for
from decision.model import SourceRef, TargetRef, VerificationActor, evidence_verification_value
from decision.verify import Claim, Diff, StoredRegions, verify as verify_one
from scripts import model_160_evidence as readers
from scripts.model_143_evidence import evidence_id, measured_by
from .helpers import (
    _arena_dataset_root_url,
    _arena_reading_row,
    _card_names,
    _folds_outside_ascii,
    _front,
)
from .matching import _evidence_date, _iso_day, _matched_interval, _matched_rank, _matched_votes
from .models import (
    ARENA_BOARDS,
    BoardReading,
    COLLECTOR,
    OBSERVATION_DATE_TYPE,
    RowFailure,
    _subject,
    _value,
)
from .ruling import _name_effort
from .transport import _reason

def _claim(model_id: str, front: Mapping[str, Any], row: Mapping[str, Any],
           board: BoardReading, collector: VerificationActor | None = None,
           *, card_identity: bool = False) -> Claim:
    """The claim a written row files. ``collector`` is the run's actor; None is the
    weekly refresh's ``COLLECTOR`` (read when called, so a caller's override holds).

    ``card_identity`` (a first row, MODEL-478) names the card only, by its display
    name, version and model id: the verifier must find the board row from the card's
    own identity, not from the board name the row copied.
    """
    display = front.get("display_name")
    names = tuple(dict.fromkeys(filter(None, (
        None if card_identity else row.get("model_id_as_evaluated"),
        display, front.get("version"), model_id.rsplit("/", 1)[-1],
        # The card's lab before its name: a board's own "lab/Name" spelling.
        f"{model_id.split('/', 1)[0]}/{display}" if card_identity and display else None,
    ))))
    if card_identity:
        # The verifier's name matcher drops a letter outside ASCII ("Foo β" reads as
        # "foo"): such a name could find another model's row, so it is not offered.
        names = tuple(name for name in names if not _folds_outside_ascii(str(name)))
    source = SourceRef(source_id=board.source_id, snapshot_ref=board.snapshot_ref,
                       cited_regions=["rows"])
    return Claim(
        target=TargetRef(kind="evidence", id=str(row["id"])),
        subject=model_id,
        names=names,
        # The effort-word test reads the card's own names, never the board label.
        registered_names=_card_names(front, model_id),
        field=str(row["benchmark_id"]),
        label=board.value_field,
        # The value the snapshot checks: with interval, n or quality flags, all of them.
        value=evidence_verification_value(row),
        unit=row.get("unit"),
        conditions={"effort": row.get("effort"), "harness": row.get("harness"),
                    "date": row.get("evidence_date")},
        collector=collector or COLLECTOR,
        sources=(source,),
    )


def _verifier_skip_reason(
    model_id: str,
    front: Mapping[str, Any],
    row: Mapping[str, Any],
    board: BoardReading,
    regions: StoredRegions,
    observed_at: str,
    extractors: Sequence[Any],
    collector: VerificationActor | None = None,
    *,
    card_identity: bool = False,
) -> tuple[str | None, tuple[Diff, ...], str]:
    """The verifier's refusal, its diffs, and an outcome tag.

    ``unowned`` means the page was read and no row belonged to the claim.
    Skip classes read the diffs. The reason text is not a class.
    """
    result = verify_one(
        _claim(model_id, front, row, board, collector, card_identity=card_identity),
        regions,
        extractors,
        today=date.fromisoformat(observed_at),
    )
    diffs = tuple(result.diffs)
    if result.outcome == "verified":
        return None, (), ""
    if diffs:
        return "; ".join(
            f"verifier: {diff.field} expected {diff.expected!r} found {diff.found!r}"
            for diff in diffs
        ), diffs, ""
    reason = (result.reason or "").strip()
    if result.outcome == "skipped" and not reason:
        return "verifier: skipped", (), "unowned"
    if result.outcome == "skipped" and all(
        part.startswith(verify.UNOWNED_REASONS) for part in reason.split("; ")
    ):
        # The page was read and no row was this claim's: say which of the four ways.
        return f"verifier: {reason}", (), "unowned"
    return f"verifier: {result.reason or result.outcome}", (), ""


def _matching_new_row(board: BoardReading, front: Mapping[str, Any]) -> Mapping[str, Any] | None:
    aliases = {
        readers.normalise_name(str(value))
        for value in (
            front.get("display_name"), front.get("version"), front.get("model_id"),
            str(front.get("model_id") or "").rsplit("/", 1)[-1],
        )
        if value
    }
    if board.effort_basis is not None:
        # This board's names drop the "Claude" of Anthropic's ("Fable 5.1").
        aliases |= {re.sub(r"^claude ", "", alias) for alias in aliases}
    matches = []
    for row in board.rows:
        identity, _ = readers.split_model_cell(_subject(row))
        if identity in aliases:
            matches.append(row)
    if board.effort_basis is not None:
        # Same-name rows differ only by effort: the card's stored effort picks one.
        stored = _stored_efforts(front, board)
        if len(stored) > 1:
            return None
        if stored:
            matches = [row for row in matches if readers._effort(row) in stored]
    return matches[0] if len(matches) == 1 else None


def _stored_efforts(front: Mapping[str, Any], board: BoardReading) -> set[str]:
    """The efforts the card's own rows from this board's host (the previous version) state."""
    host = urllib.parse.urlparse(board.source_url).netloc
    efforts: set[str] = set()
    for row in (front.get("benchmarks") or {}).get("evidence") or []:
        if row.get("benchmark_id") != board.effort_basis \
                or urllib.parse.urlparse(str(row.get("source_url") or "")).netloc != host:
            continue
        name = str(row.get("model_id_as_evaluated") or "")
        effort = row.get("effort") or readers.structured_name_effort(
            name, _card_names(front))
        if effort:
            efforts.add(str(effort).casefold())
    return efforts


def _agent_configuration(board: BoardReading, row: Mapping[str, Any], effort: str | None) -> str:
    agent = row.get("agent")
    if not agent:
        return ""
    return (f"{urllib.parse.urlparse(board.source_url).netloc.removeprefix('www.')} leaderboard row read "
            f"{board.observed_at}: agent {agent}"
            + (f", reasoning effort {effort}" if effort else "") + ".")


def _evidence_template(
    root: Path, board: BoardReading, benchmark_id: str,
    fronts: Iterable[Mapping[str, Any]] | None = None,
) -> Mapping[str, Any] | None:
    """The unit and source kind a new row on ``benchmark_id`` copies from the cards.

    ``fronts`` is the catalogue's front matter, in path order, for a caller that
    already parsed it; None reads every card under ``root``.
    """
    if board.row_template is not None:
        return {**board.row_template, "source_url": board.source_url}
    allowed_urls = board.card_urls or frozenset({board.source_url})
    templates = []
    if fronts is None:
        fronts = (_front(path) for path in sorted((root / "models").glob("*/*.md")))
    for front in fronts:
        for row in (front.get("benchmarks") or {}).get("evidence") or []:
            if row.get("benchmark_id") == benchmark_id \
                    and str(row.get("source_url") or "") in allowed_urls:
                templates.append(row)
    signatures = {
        (row.get("unit"), row.get("source_kind"))
        for row in templates
    }
    if len(signatures) != 1:
        return None
    return templates[0]


def _stored_score(raw: float, row: Mapping[str, Any]) -> float:
    """The score a card stores for this reading.

    An Arena dataset-root row uses ``round(value, 2)``, the same rule as a
    refresh. Every other row keeps the precision ``_value`` returned.
    """
    if _arena_reading_row(row):
        return round(float(raw), 2)
    return float(raw)


#: An added Arena dataset row's date is the board's ``leaderboard_publish_date``: the
#: vocabulary every other Arena dataset-root row on the cards uses (MODEL-511).
PUBLISHED_DATE_TYPE = "published"


def _added_date_type(board: BoardReading, row: Mapping[str, Any], source_url: str) -> str:
    """``published`` for an Arena dataset-root row the board dates; ``evaluated`` otherwise."""
    if _arena_dataset_root_url(source_url) and row.get("leaderboard_publish_date"):
        return PUBLISHED_DATE_TYPE
    return OBSERVATION_DATE_TYPE


def _arena_reading_fields(
    benchmark_id: str, matched: Mapping[str, Any], score: float,
) -> dict[str, Any]:
    """``configuration``, ``interval`` and ``n`` for an added Arena dataset-root row.

    The sentence quotes the reading in the form the weekly refresh retells on peer rows:
    the subset, the category, ``leaderboard_publish_date``, then ``Rating <score>
    [<lower>, <upper>], <n> votes, rank <rank>.`` A figure the dataset row does not
    state is left out of the sentence and the field, so the next refresh never meets a
    quote it cannot rewrite. An interval that does not contain the score is left out.
    """
    config, category = ARENA_BOARDS.get(benchmark_id, (None, None))
    if config is None:
        return {}
    interval, _reason = _matched_interval(matched, score)
    votes = _matched_votes(matched)
    rank = _matched_rank(matched)
    publish = _iso_day(matched.get("leaderboard_publish_date")) or None
    head = f"LMArena leaderboard dataset, subset {config}, category {category}"
    if publish:
        head += f", leaderboard_publish_date {publish}"
    reading = f"Rating {score:.2f}"
    if interval is not None:
        reading += f" [{interval[0]:.2f}, {interval[1]:.2f}]"
    if votes is not None:
        reading += f", {votes} votes"
    if rank is not None:
        reading += f", rank {rank}"
    fields: dict[str, Any] = {"configuration": f"{head}. {reading}."}
    if interval is not None:
        fields["interval"] = [interval[0], interval[1]]
    if votes is not None:
        fields["n"] = votes
    return fields


def _new_evidence(
    *, root: Path, model_id: str, front: Mapping[str, Any], board: BoardReading,
) -> tuple[list[dict[str, Any]], list[RowFailure]]:
    matched = _matching_new_row(board, front)
    if matched is None or matched.get(board.value_field) is None:
        return [], []
    return _rows_for_match(root=root, model_id=model_id, board=board, matched=matched)


def _rows_for_match(
    *, root: Path, model_id: str, board: BoardReading, matched: Mapping[str, Any],
    templates: dict[str, Mapping[str, Any] | None] | None = None,
    fronts: Sequence[Mapping[str, Any]] | None = None,
) -> tuple[list[dict[str, Any]], list[RowFailure]]:
    """The rows one matched board row adds to ``model_id``'s card, one per benchmark.

    ``templates`` caches ``_evidence_template`` per benchmark for a caller that
    builds many rows in one run; ``fronts`` is the parsed catalogue it reads.
    """
    rows: list[dict[str, Any]] = []
    failures: list[RowFailure] = []
    for benchmark_id in sorted(board.benchmark_ids):
        if templates is not None and benchmark_id in templates:
            template = templates[benchmark_id]
        else:
            template = _evidence_template(root, board, benchmark_id, fronts)
            if templates is not None:
                templates[benchmark_id] = template
        if template is None:
            failures.append(RowFailure(
                model_id, benchmark_id, board.source_url,
                "no unambiguous evidence metadata template for this registered board",
            ))
            continue
        source_url = template["source_url"]
        raw = _value(board, matched, str(template["unit"]))
        score = _stored_score(raw, {"benchmark_id": benchmark_id, "source_url": source_url})
        row = {
            "benchmark_id": benchmark_id,
            "model_id_as_evaluated": _subject(matched),
            "score": score,
            "unit": template["unit"],
            "source_url": source_url,
            "source_kind": template["source_kind"],
            "evidence_date": _evidence_date(board, matched),
            "date_type": _added_date_type(board, matched, str(source_url)),
            "observed_at": board.observed_at,
            "verified_at": board.observed_at,
            "benchmark_version": template.get("benchmark_version", "") if board.row_template else "",
            "configuration": "",
            # CC BY 4.0 asks for credit where the data is shown (MODEL-508).
            "limitations": credit_for(source_url) or "",
            "measured_by": measured_by(template),
            "effort": _name_effort(_subject(matched)) if board.effort_basis is None else None,
            "harness": template.get("harness") if board.row_template else None,
            "sources": [SourceRef(
                source_id=board.source_id,
                snapshot_ref=board.snapshot_ref,
                cited_regions=["rows"],
            ).model_dump(mode="json")],
        }
        if _arena_reading_row(row):
            # The reading the weekly refresh writes on peer rows (MODEL-511), with the
            # interval and vote count beside the score, where peer rows keep them.
            reading = _arena_reading_fields(benchmark_id, matched, float(score))
            row["configuration"] = reading.pop("configuration", "")
            row = {**{key: row[key] for key in ("benchmark_id", "model_id_as_evaluated",
                                                "score", "unit")},
                   **reading, **row}
        if board.effort_basis is not None:
            effort = readers._effort(matched)
            if effort not in verify.EFFORT_LEVELS:
                failures.append(RowFailure(
                    model_id, benchmark_id, board.source_url,
                    f"board row states no known reasoning effort ({effort!r})",
                ))
                continue
            row["effort"] = effort
            row["configuration"] = _agent_configuration(board, matched, row["effort"])
        row["id"] = evidence_id(model_id, row)
        rows.append(row)
    return rows, failures


def _append_evidence(path: Path, rows: Sequence[Mapping[str, Any]]) -> None:
    from schema.benchmark_values import validate_card_rows

    validate_card_rows(path, rows)
    text = path.read_text(encoding="utf-8")
    parts = text.split("---", 2)
    # Append to the block list as text, so the rest of the card is untouched.
    front, blocks = parts[1], "".join(readers.new_row_block(dict(row)) for row in rows)
    head, empty = "\n  evidence:\n  - ", "\n  evidence: []\n"
    if head in front or empty in front:
        if head in front:
            start = front.index(head) + len(head)
            after = re.compile(r"^(?:  [a-z]|[a-z])", re.M).search(front, start)
            end = after.start() if after else len(front)
            front = front[:end] + blocks + front[end:]
        else:
            front = front.replace(empty, "\n  evidence:\n" + blocks, 1)
        path.write_text("---".join((parts[0], front, parts[2])), encoding="utf-8")
        return
    front = yaml.safe_load(parts[1]) or {}
    benchmarks = dict(front.get("benchmarks") or {})
    evidence = list(benchmarks.get("evidence") or [])
    evidence.extend(dict(row) for row in rows)
    benchmarks["evidence"] = evidence
    front["benchmarks"] = benchmarks
    path.write_text(
        "---\n" + yaml.dump(front, sort_keys=False, allow_unicode=True) + "---" + parts[2],
        encoding="utf-8",
    )


def _premier_cards(root: Path) -> dict[str, Path]:
    selected = {row["model_id"] for row in
                yaml.safe_load((root / "premier" / "slice-1.yaml").read_text())[
                    "models"
                ]}
    cards: dict[str, Path] = {}
    for path in sorted((root / "models").glob("*/*.md")):
        front = _front(path)
        if front.get("model_id") in selected:
            cards[str(front["model_id"])] = path
    missing = selected - cards.keys()
    if missing:
        raise ValueError(f"premier cards missing: {', '.join(sorted(missing))}")
    return cards


def _selected_cards(root: Path, model_ids: Iterable[str] | None) -> dict[str, Path]:
    """Load the premier set by default, or an explicit release-signal scope."""
    if model_ids is None:
        return _premier_cards(root)
    selected = set(model_ids)
    cards: dict[str, Path] = {}
    for path in sorted((root / "models").glob("*/*.md")):
        model_id = str(_front(path).get("model_id") or "")
        if model_id in selected:
            cards[model_id] = path
    missing = selected - cards.keys()
    if missing:
        raise ValueError(f"selected cards missing: {', '.join(sorted(missing))}")
    return cards
