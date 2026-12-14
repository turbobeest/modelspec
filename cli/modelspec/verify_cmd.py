"""``modelspec verify``: verification and decision-engine accuracy.

Reads the queue in ``verification/queue/events.jsonl``, re-reads each claim from
its retained source copy with the deterministic extractors, appends verification
records to ``verification/log.jsonl`` and prints a summary. Cite-only sources
are marked checked without reading a copy or logging a verification. A derived
hardware-fit fact is recomputed from the data under ``--root`` (its card inputs
and ``hardware/``), never read from a page (MODEL-577). Pass
``--llm-reader claude`` (Claude Sonnet) or ``--llm-reader mistral`` (Mistral
Large on the local ollama host) to add a prose reader after the deterministic
readers, and a licence reader for ``licence.*`` claims cited to a licence or
terms source. Canonical MIT and Apache-2.0 texts are verified by
``CanonicalLicenceExtractor`` without ``--llm-reader``. A reader is only asked
about values collected by another model
family. The two readers share one completion function and one call budget.
"""

from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

import typer

from decision import verify as v
from decision.sources import CopyStore

#: ``--llm-reader`` name -> the prose and licence factories in ``decision.verify``.
READERS = {"claude": "claude_extractor", "mistral": "mistral_extractor"}
LICENCE_READERS = {
    "claude": "claude_licence_extractor",
    "mistral": "mistral_licence_extractor",
}

app = typer.Typer(
    help="Verify queued values or run decision-engine accuracy checks.",
    invoke_without_command=True,
    no_args_is_help=False,
)


@app.callback()
def verify(
    ctx: typer.Context,
    changed_only: bool = typer.Option(
        False, "--changed-only", help="Only values re-queued by source change detection."
    ),
    root: Path = typer.Option(v.REPO_ROOT, "--root", help="Repository root."),
    llm_reader: str | None = typer.Option(
        None, "--llm-reader", help="Independent prose reader: claude or mistral."
    ),
    as_json: bool = typer.Option(False, "--json", help="Machine-readable output."),
    skip_absent_copies: bool = typer.Option(
        False, "--skip-absent-copies",
        help="For a job that verifies the whole queue against a cache that holds "
             "only the copies it fetched itself.",
    ),
    only: str | None = typer.Option(
        None, "--only",
        help="Only claims whose target id starts with this prefix. Other pending claims stay pending.",
    ),
) -> None:
    """Verify queued facts and evidence against their sources (two keys)."""
    if ctx.invoked_subcommand is not None:
        return
    directory = root / "verification"
    extractors = v.deterministic_extractors()
    if llm_reader is not None:
        if llm_reader not in READERS:
            raise typer.BadParameter(
                f"supported readers: {', '.join(READERS)}", param_hint="--llm-reader"
            )
        prose = getattr(v, READERS[llm_reader])()
        extractors.append(prose)
        extractors.append(getattr(v, LICENCE_READERS[llm_reader])(
            complete=prose.complete, cache=prose.cache,
        ))
    report = v.run(
        v.Queue(directory),
        v.VerificationLog(directory),
        v.StoredRegions(
            CopyStore(), v.load_sources(root / "registry" / "sources.yaml"),
            skip_absent_copies=skip_absent_copies,
            data_root=root,
        ),
        extractors,
        today=datetime.now(UTC).date(),
        changed_only=changed_only,
        only=only,
    )
    if as_json:
        typer.echo(json.dumps({"command": "verify", **report.to_dict()}, indent=2))
        return
    scope = "re-queued by change detection" if changed_only else "queued"
    typer.echo(f"Checked what was {scope}: {len(report.results)} value(s).")
    for outcome, n in report.counts.items():
        if outcome == "skipped_no_copy":
            continue
        typer.echo(f"  {outcome}: {n}")
        if outcome == "skipped":
            typer.echo(f"    no copy: {report.counts['skipped_no_copy']}")
    for r in report.results:
        if r.outcome == "verified":
            continue
        detail = (
            "; ".join(f"{d.field}: expected {d.expected}, found {d.found}" for d in r.diffs)
            or r.reason
            or ""
        )
        typer.echo(f"  {r.outcome:<11} {v.ref_str(r.target)}  {detail}")
    for t in report.unknown:
        typer.echo(f"  no claim filed for re-queued {v.ref_str(t)}")


def _load_accuracy_harness():
    """Load the repository-local accuracy harness without a static ``scripts`` import."""
    import importlib.util
    import sys

    existing = sys.modules.get("scripts.accuracy")
    if existing is not None:
        return existing
    path = v.REPO_ROOT / "scripts" / "accuracy.py"
    spec = importlib.util.spec_from_file_location("scripts.accuracy", path)
    if spec is None or spec.loader is None:
        raise typer.BadParameter(f"accuracy harness not found at {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules["scripts.accuracy"] = module
    spec.loader.exec_module(module)
    return module


def accuracy(
    profile: str = typer.Option("pr", "--profile", help="pr, data-pr, or nightly."),
    output_dir: Path = typer.Option(Path("accuracy-report"), "--output-dir"),
    root: Path = typer.Option(v.REPO_ROOT, "--root", help="Repository root."),
    config: Path | None = typer.Option(None, "--config", help="Accuracy config YAML."),
    snapshot_file: Path | None = typer.Option(None, "--snapshot-file"),
    report_date: str | None = typer.Option(None, "--date", help="Report date, YYYY-MM-DD."),
    llm_reader: str | None = typer.Option(None, "--llm-reader"),
    sample_size: int | None = typer.Option(None, "--sample-size"),
    seed: str | None = typer.Option(None, "--seed"),
) -> None:
    """Run the decision-engine accuracy harness and print its Markdown report."""
    harness = _load_accuracy_harness()

    if profile not in harness.PROFILES:
        raise typer.BadParameter(
            "supported profiles: " + ", ".join(harness.PROFILES),
            param_hint="--profile",
        )
    try:
        day = date.fromisoformat(report_date) if report_date else datetime.now(UTC).date()
    except ValueError as exc:
        raise typer.BadParameter("expected YYYY-MM-DD", param_hint="--date") from exc
    report = harness.run_profile(
        root=root,
        config_path=config or root / "accuracy.yaml",
        profile=profile,
        output_dir=output_dir,
        snapshot_file=snapshot_file,
        as_of=day,
        llm_reader=llm_reader,
        sample_size=sample_size,
        random_seed=seed,
    )
    markdown, payload = harness.write_report(report, output_dir)
    typer.echo(markdown.read_text(encoding="utf-8"), nl=False)
    typer.echo(f"JSON: {payload}")
    if report.status == "fail":
        raise typer.Exit(1)


# The accuracy harness runs repository tests and reads repository-only recall
# material. Keep it available in a source checkout, but do not advertise a
# command that an installed wheel cannot execute.
if (v.REPO_ROOT / "scripts" / "accuracy.py").is_file():
    app.command("accuracy")(accuracy)
