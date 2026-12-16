"""The thin modelspec-dev client. All decisions come from the hosted API."""

from __future__ import annotations

import base64
import json
import re
import sys
from collections.abc import Callable
from importlib.resources import files
from pathlib import Path
from typing import Any

import click
import typer
import yaml
from jsonschema import Draft202012Validator
from typer.core import TyperCommand, TyperGroup

from . import auth, setup
from . import verify as verify_mod
from .client import Client
from .errors import ClientError, fail, guide_version_notice
from .guidance import BUNDLE, HELP, TEXT, next_steps, orientation, orientation_lines, procurement
from .spec import bound_decide_request, load_spec, validate_spec


def _json_mode(ctx: click.Context, option: bool = False) -> bool:
    return option or ctx.find_root().meta.get("json_mode", False)


def _usage(ctx: click.Context) -> None:
    fail(
        ClientError(
            "usage_error", extra_next=[TEXT["command_help"].format(command=ctx.command_path)]
        ),
        command=ctx.command_path,
        as_json=_json_mode(ctx),
    )


class RecoveryCommand(TyperCommand):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        try:
            return super().parse_args(ctx, args)
        except Exception as error:
            if getattr(error, "exit_code", None) == 2:
                _usage(ctx)
            raise

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ClientError as error:
            fail(error, command=ctx.command_path, as_json=_json_mode(ctx))
        except (click.Abort, typer.Abort, KeyboardInterrupt, EOFError):
            fail(ClientError("interrupted"), command=ctx.command_path, as_json=_json_mode(ctx))
        except Exception as error:
            if getattr(error, "exit_code", None) == 2:
                _usage(ctx)
            raise


class RecoveryGroup(TyperGroup):
    def parse_args(self, ctx: click.Context, args: list[str]) -> list[str]:
        ctx.find_root().meta["json_mode"] = _json_mode(ctx) or "--json" in args
        try:
            return super().parse_args(ctx, args)
        except Exception as error:
            if getattr(error, "exit_code", None) == 2:
                _usage(ctx)
            raise

    def resolve_command(self, ctx: click.Context, args: list[str]) -> Any:
        try:
            return super().resolve_command(ctx, args)
        except Exception as error:
            if getattr(error, "exit_code", None) == 2:
                _usage(ctx)
            raise

    def invoke(self, ctx: click.Context) -> Any:
        try:
            return super().invoke(ctx)
        except ClientError as error:
            fail(error, command=ctx.command_path, as_json=_json_mode(ctx))
        except (click.Abort, typer.Abort, KeyboardInterrupt, EOFError):
            fail(ClientError("interrupted"), command=ctx.command_path, as_json=_json_mode(ctx))


app = typer.Typer(
    name="modelspec",
    cls=RecoveryGroup,
    help=HELP["root"],
    invoke_without_command=True,
    no_args_is_help=False,
    add_completion=False,
)
help_app = typer.Typer(cls=RecoveryGroup, help=HELP["agent"], invoke_without_command=True)
setup_app = typer.Typer(cls=RecoveryGroup, help=HELP["setup"])
auth_app = typer.Typer(cls=RecoveryGroup, help=HELP["auth"])
app.add_typer(help_app, name="help")
app.add_typer(setup_app, name="setup")
app.add_typer(auth_app, name="auth")


def _orientation(ctx: click.Context, as_json: bool) -> None:
    typer.echo(
        json.dumps(orientation(), ensure_ascii=False)
        if _json_mode(ctx, as_json)
        else "\n".join(orientation_lines())
    )


@app.callback()
def root(
    ctx: typer.Context,
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
    version: bool = typer.Option(False, "--version", help=HELP["version"]),
) -> None:
    if version:
        data = {"cli_version": BUNDLE["cli_version"], "guide_version": BUNDLE["guide_version"]}
        typer.echo(
            json.dumps(data)
            if _json_mode(ctx, as_json)
            else f"modelspec-dev {data['cli_version']}\n"
            + TEXT["guide_version"].format(version=data["guide_version"])
        )
        raise typer.Exit()
    if ctx.invoked_subcommand is None:
        _orientation(ctx, as_json)


@help_app.callback()
def help_root(ctx: typer.Context) -> None:
    if ctx.invoked_subcommand is None:
        _orientation(ctx, False)


@help_app.command("agent", cls=RecoveryCommand, help=HELP["agent"])
def help_agent(
    ctx: typer.Context, as_json: bool = typer.Option(False, "--json", help=HELP["json"])
) -> None:
    _orientation(ctx, as_json)


@app.command("key", cls=RecoveryCommand, help=HELP["key"])
def key(
    ctx: typer.Context, as_json: bool = typer.Option(False, "--json", help=HELP["json"])
) -> None:
    data = procurement()
    typer.echo(
        json.dumps(data, ensure_ascii=False)
        if _json_mode(ctx, as_json)
        else "\n".join(
            (
                data["price"],
                data["how"],
                TEXT["human_label"].format(message=data["tell_the_human"]),
                TEXT["next_label"],
                *data["next"],
            )
        )
    )


@auth_app.command("set", cls=RecoveryCommand, help=HELP["auth"])
def auth_set(
    ctx: typer.Context,
    stdin: bool = typer.Option(False, "--stdin", help=HELP["stdin"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    value = (
        sys.stdin.read(4098)
        if stdin
        else typer.prompt(TEXT["key_prompt"], hide_input=True, err=True)
    )
    path = auth.store_key(value)
    message = TEXT["key_saved"].format(path=path)
    typer.echo(
        json.dumps(
            {
                "stored": True,
                "path": str(path),
                "message": message,
                "next": [TEXT["orientation_next"][-1]],
            }
        )
        if _json_mode(ctx, as_json)
        else message
    )


@setup_app.command("mcp", cls=RecoveryCommand, help=HELP["setup"])
def setup_mcp(
    ctx: typer.Context,
    client: str = typer.Option(..., "--client", help=HELP["client"]),
    config: str | None = typer.Option(None, "--config", help=HELP["config"]),
    write: bool = typer.Option(False, "--write", help=HELP["write"]),
    yes: bool = typer.Option(False, "--yes", help=HELP["yes"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    data, text = setup.prepare(client, config)
    if write:
        data.update(setup.write(client, config, yes=yes, as_json=_json_mode(ctx, as_json)))
        text += "\n" + data["message"]
    typer.echo(json.dumps(data, ensure_ascii=False) if _json_mode(ctx, as_json) else text)


def _response(
    ctx: click.Context,
    client: Client,
    response: Any,
    as_json: bool,
    *,
    human_renderer: Callable[[dict[str, Any]], str] | None = None,
) -> None:
    if client.guide_changed:
        guide_version_notice(_json_mode(ctx, as_json))
    if _json_mode(ctx, as_json):
        typer.echo(response.text, nl=False)
    else:
        body = response.json()
        if human_renderer is None:
            typer.echo(json.dumps(body, indent=2, ensure_ascii=False))
            return
        try:
            text = human_renderer(body)
        except (KeyError, TypeError, AttributeError, ValueError, IndexError):
            raise ClientError("unexpected_response", recovery="network") from None
        typer.echo(text)


def _spec_body(client: Client, spec: str | None, template: str | None) -> dict[str, Any]:
    if (spec is None) == (template is None):
        raise ClientError("spec_source", recovery="spec")
    if spec is not None:
        body = load_spec(spec)
    else:
        response = client.request(
            "GET",
            "/v1/vocabulary",
            params={"section": "templates", "id": template, "detail": "full"},
        )
        try:
            rows = response.json().get("templates", [])
            if not isinstance(rows, list):
                raise ClientError("unexpected_response", recovery="network")
            row = next(
                (item for item in rows if isinstance(item, dict) and item.get("id") == template),
                None,
            )
            if row is None or not isinstance(row.get("spec"), dict):
                raise ClientError("unknown_template", recovery="spec")
            body = row["spec"]
            validate_spec(body)
        except ClientError as error:
            if client.guide_changed:
                error.next.extend(next_steps("upgrade"))
            raise
    return body


def _build_savings_receipt_request(
    *,
    savings_file: Path | None,
    baseline: str | None,
    period: str | None,
    input_tokens: int | None,
    output_tokens: int | None,
    cached_input_tokens: int | None,
    max_call_input_tokens: int | None,
    batch: bool,
) -> dict[str, Any] | None:
    individual_set = any(
        value is not None
        for value in (baseline, period, input_tokens, output_tokens, cached_input_tokens, max_call_input_tokens)
    ) or batch
    if savings_file is not None and individual_set:
        raise ClientError(
            "savings_receipt_usage",
            body={
                "error": {
                    "code": "savings_receipt_usage",
                    "message": "--savings-file cannot be combined with individual --savings-* flags.",
                }
            },
            recovery="usage",
        )
    if savings_file is not None:
        try:
            text = savings_file.read_text(encoding="utf-8")
            try:
                loaded = json.loads(text)
            except ValueError:
                loaded = yaml.safe_load(text)
        except (OSError, UnicodeError, yaml.YAMLError, ValueError):
            raise ClientError(
                "savings_file_unreadable",
                body={
                    "error": {
                        "code": "savings_file_unreadable",
                        "message": f"Could not read savings profile from {savings_file}.",
                    }
                },
                recovery="spec",
            ) from None
        if not isinstance(loaded, dict):
            raise ClientError(
                "savings_file_unreadable",
                body={
                    "error": {
                        "code": "savings_file_unreadable",
                        "message": "Savings file must contain a JSON or YAML object.",
                    }
                },
                recovery="spec",
            )
        return loaded
    if not individual_set:
        return None
    if baseline is None or period is None or input_tokens is None or output_tokens is None:
        raise ClientError(
            "savings_receipt_usage",
            body={
                "error": {
                    "code": "savings_receipt_usage",
                    "message": (
                        "Savings receipt flags require --savings-baseline, --savings-period, "
                        "--savings-input-tokens, and --savings-output-tokens."
                    ),
                }
            },
            recovery="usage",
        )
    volume: dict[str, Any] = {
        "period": period,
        "input_tokens": input_tokens,
        "output_tokens": output_tokens,
        "cached_input_tokens": 0 if cached_input_tokens is None else cached_input_tokens,
    }
    if max_call_input_tokens is not None:
        volume["max_call_input_tokens"] = max_call_input_tokens
    return {
        "baseline_offering_id": baseline,
        "volume": volume,
        "batch": batch,
    }


@app.command("decide", cls=RecoveryCommand, help=HELP["decide"])
def decide(
    ctx: typer.Context,
    spec: str | None = typer.Option(None, "--spec", help=HELP["spec"]),
    template: str | None = typer.Option(None, "--template", help=HELP["template"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
    router_format: str | None = typer.Option(
        None, "--emit-router-config", metavar="FORMAT", help=HELP["router_format"]
    ),
    out: Path | None = typer.Option(None, "--out", help=HELP["router_out"]),
    include_rest: bool = typer.Option(False, "--include-rest", help=HELP["include_rest"]),
    include_thin: bool = typer.Option(False, "--include-thin", help=HELP["include_thin"]),
    savings_file: Path | None = typer.Option(
        None, "--savings-file", help="YAML or JSON workload profile for savings_receipt."
    ),
    savings_baseline: str | None = typer.Option(
        None, "--savings-baseline", help="Canonical baseline offering ID for a savings receipt."
    ),
    savings_period: str | None = typer.Option(
        None, "--savings-period", help="Volume period: per_call or monthly."
    ),
    savings_input_tokens: int | None = typer.Option(
        None, "--savings-input-tokens", help="Uncached billable input tokens for the period."
    ),
    savings_output_tokens: int | None = typer.Option(
        None, "--savings-output-tokens", help="Billable output tokens for the period."
    ),
    savings_cached_input_tokens: int | None = typer.Option(
        None, "--savings-cached-input-tokens", help="Cached input tokens read for the period."
    ),
    savings_max_call_input_tokens: int | None = typer.Option(
        None, "--savings-max-call-input-tokens", help="Peak per-call input tokens for monthly volumes."
    ),
    savings_batch: bool = typer.Option(
        False, "--savings-batch", help="Price tokens against batch rates instead of standard rates."
    ),
    attest_out: Path | None = typer.Option(
        None, "--attest-out", help="Write the returned decision attestation JSON to this file."
    ),
) -> None:
    client = Client(auth.require_key())
    message = None
    if router_format is None:
        if out is not None or include_rest or include_thin:
            message = TEXT["router"]["needs_format"]
    elif router_format not in ("litellm", "openrouter", "json"):
        message = TEXT["router"]["unknown_format"].format(format=repr(router_format))
    elif _json_mode(ctx, as_json) and out is None:
        message = TEXT["router"]["json_needs_out"]
    if message is not None:
        raise ClientError("router_config_usage", body={"error": {
            "code": "router_config_usage", "message": message,
        }}, extra_next=[TEXT["command_help"].format(command=ctx.command_path)])
    savings_payload = _build_savings_receipt_request(
        savings_file=savings_file,
        baseline=savings_baseline,
        period=savings_period,
        input_tokens=savings_input_tokens,
        output_tokens=savings_output_tokens,
        cached_input_tokens=savings_cached_input_tokens,
        max_call_input_tokens=savings_max_call_input_tokens,
        batch=savings_batch,
    )
    body = bound_decide_request(_spec_body(client, spec, template))
    if router_format is not None:
        body = {**body, "router_config": {
            "format": router_format, "include_rest": include_rest, "include_thin": include_thin,
        }}
    if savings_payload is not None:
        body = {**body, "savings_receipt": savings_payload}
    response = client.request("POST", "/v1/decide", body=body)
    if attest_out is not None:
        parsed_body = response.json()
        attestation = parsed_body.get("attestation")
        if not isinstance(attestation, dict):
            raise ClientError(
                "attestation_absent",
                body={
                    "error": {
                        "code": "attestation_absent",
                        "message": "The response did not include an attestation envelope.",
                    }
                },
                recovery="usage",
            )
        try:
            attest_out.write_text(
                json.dumps(attestation, indent=2, ensure_ascii=False) + "\n", encoding="utf-8"
            )
        except OSError:
            raise ClientError("unwritable", recovery="usage") from None
    if router_format is not None:
        config = response.json().get("router_config")
        if not isinstance(config, str) or not config:
            raise ClientError("unexpected_response", recovery="network")
        if out is None:
            if client.guide_changed:
                guide_version_notice(_json_mode(ctx, as_json))
            typer.echo(config, nl=False)
            return
        try:
            out.write_text(config, encoding="utf-8")
        except OSError:
            raise ClientError("unwritable", extra_next=[
                TEXT["router"]["write_next"].format(path=out),
            ]) from None
        typer.echo(TEXT["router"]["written"].format(format=router_format, path=out), err=True)
    if savings_payload is not None and not _json_mode(ctx, as_json):
        def _render_with_receipt(payload: dict[str, Any]) -> str:
            text = json.dumps(payload, indent=2, ensure_ascii=False)
            receipt = payload.get("savings_receipt")
            if isinstance(receipt, dict):
                return text + "\n\n" + verify_mod.render_receipt_text(receipt)
            return text

        _response(ctx, client, response, as_json, human_renderer=_render_with_receipt)
        return
    _response(ctx, client, response, as_json)


@app.command(
    "verify",
    cls=RecoveryCommand,
    help="Verify a saved REV-8 decision attestation and REV-10 savings receipt offline, without an API key or network calls.",
)
def verify(
    ctx: typer.Context,
    attestation_file: Path = typer.Argument(..., help="Saved attestation or decision JSON file."),
    decision: Path | None = typer.Option(
        None, "--decision", help="Optional full decision JSON file to check decision_digest and mirror consistency."
    ),
    keys_file: Path | None = typer.Option(
        None, "--keys-file", help="Optional JSON file of Ed25519 attestation public keys."
    ),
    public_key: list[str] | None = typer.Option(
        None, "--public-key", help="Optional KEY_ID=BASE64 Ed25519 public key override (repeatable)."
    ),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    try:
        doc = json.loads(attestation_file.read_text(encoding="utf-8"))
    except (OSError, UnicodeError, ValueError):
        raise ClientError(
            "attestation_unreadable",
            body={"error": {"code": "attestation_unreadable", "message": f"Could not read JSON from {attestation_file}."}},
            recovery="usage",
        ) from None
    decision_doc = None
    if decision is not None:
        try:
            decision_doc = json.loads(decision.read_text(encoding="utf-8"))
        except (OSError, UnicodeError, ValueError):
            raise ClientError(
                "decision_unreadable",
                body={"error": {"code": "decision_unreadable", "message": f"Could not read JSON from {decision}."}},
                recovery="usage",
            ) from None
    try:
        pinned_keys = verify_mod.load_pinned_keys(None)
        keys = dict(pinned_keys)
        key_sources = {kid: "pinned" for kid in pinned_keys}
        if keys_file is not None:
            for kid, raw_pub in verify_mod.load_pinned_keys(keys_file).items():
                if kid in pinned_keys:
                    raise ClientError(
                        "pinned_key_override_refused",
                        body={
                            "error": {
                                "code": "pinned_key_override_refused",
                                "message": f"--keys-file cannot override pinned key_id {kid!r}.",
                            }
                        },
                        recovery="usage",
                    )
                keys[kid] = raw_pub
                key_sources[kid] = "supplied"
        for entry in public_key or ():
            if "=" not in entry:
                raise ValueError(f"invalid --public-key {entry!r}; expected KEY_ID=BASE64")
            kid, b64 = entry.split("=", 1)
            kid = kid.strip()
            raw_pub = base64.b64decode(b64.strip(), validate=True)
            if not kid or len(raw_pub) != 32:
                raise ValueError(f"invalid Ed25519 public key for {kid!r}")
            if kid in pinned_keys:
                raise ClientError(
                    "pinned_key_override_refused",
                    body={
                        "error": {
                            "code": "pinned_key_override_refused",
                            "message": f"--public-key cannot override pinned key_id {kid!r}.",
                        }
                    },
                    recovery="usage",
                )
            keys[kid] = raw_pub
            key_sources[kid] = "supplied"
    except ClientError:
        raise
    except (OSError, ValueError) as exc:
        raise ClientError(
            "invalid_public_key",
            body={"error": {"code": "invalid_public_key", "message": str(exc)}},
            recovery="usage",
        ) from None
    report = verify_mod.verify_document(
        doc, public_keys=keys, decision=decision_doc, key_sources=key_sources
    )
    if _json_mode(ctx, as_json):
        typer.echo(json.dumps(report, ensure_ascii=False))
    else:
        status_label = "VERIFIED" if report["ok"] else "FAILED"
        lines = [f"Attestation verification: {status_label}"]
        if report.get("key_source") == "pinned":
            lines.append(f"  Key source: pinned ({report.get('key_id')})")
        elif report.get("key_source") == "supplied":
            lines.append(
                f"  Key source: supplied ({report.get('key_id')}; NOT pinned in modelspec CLI)"
            )
        for check in report["checks"]:
            mark = "PASS" if check["passed"] else "FAIL"
            lines.append(f"  [{mark}] {check['name']}: {check['detail']}")
        typer.echo("\n".join(lines))
    if not report["ok"]:
        raise typer.Exit(code=1)


def _not_applicable_value(reason: str | None) -> str:
    """A compared fact that does not apply to the model's class, with its reason if given."""
    return f"not applicable ({reason})" if reason else "not applicable"


def _comparison_value(value: dict[str, Any]) -> str:
    if "not_applicable_reason" in value:
        return _not_applicable_value(value["not_applicable_reason"])
    copy = TEXT["comparison"]
    shown = (
        copy["unknown"]
        if value.get("value") is None
        else json.dumps(value["value"], ensure_ascii=False)
    )
    if value.get("unit"):
        shown = copy["unit"].format(value=shown, unit=value["unit"])
    if value.get("interval") is not None:
        shown = copy["interval"].format(value=shown, interval=json.dumps(value["interval"]))
    if value.get("records"):
        shown = copy["records"].format(value=shown, records=", ".join(value["records"]))
    return shown


def _comparison_offering(offering: dict[str, Any]) -> str:
    copy = TEXT["comparison"]
    details = ", ".join(
        f"{name}={offering[name]}"
        for name in ("provider", "region", "tier")
        if offering.get(name) is not None
    )
    return copy["offering_ref"].format(
        model=offering.get("model", copy["unknown"]),
        details=copy["offering_details"].format(details=details) if details else "",
    )


def _comparison_text(body: dict[str, Any]) -> str:
    copy = TEXT["comparison"]
    result = body["result"]
    snapshots, status = result["snapshot"], result["status"]
    lines = [
        copy["header"].format(
            old=snapshots["old"]["id"],
            new=snapshots["new"]["id"],
            old_status=status["old"],
            new_status=status["new"],
        ),
        copy["counts"].format(**result["counts"]),
    ]
    for model in result["models"]:
        if model.get("entered"):
            kind = "entered"
        elif model.get("left"):
            kind = "departed"
        else:
            kind = "changed"
        lines.extend(["", copy["model"].format(model=model["model"], kind=copy[kind])])
        if model.get("left"):
            lines.append(
                copy["reason"].format(reason=model["left"].get("reason", copy["unknown"]))
            )
        if model.get("rank_changed"):
            lines.append(copy["rank"].format(**model["rank_changed"]))
        if model.get("may_qualify"):
            lines.append(
                copy["may_qualify"].format(**{
                    side: ", ".join(model["may_qualify"].get(side) or []) or copy["none"]
                    for side in ("old", "new")
                })
            )
        for change in model.get("values") or []:
            name = change.get("kind", copy["unknown"])
            if name == "facet":
                name = change.get("facet", name)
            elif name == "capability":
                name = copy["capability"].format(domain=change.get("domain", copy["unknown"]))
            lines.append(
                copy["value"].format(
                    name=name,
                    old=_comparison_value(change.get("old") or {}),
                    new=_comparison_value(change.get("new") or {}),
                )
            )
            offering = change.get("offering")
            if offering:
                if "old" in offering and "new" in offering:
                    lines.append(
                        copy["offering_change"].format(
                            old=_comparison_offering(offering["old"]),
                            new=_comparison_offering(offering["new"]),
                        )
                    )
                else:
                    lines.append(copy["offering"].format(offering=_comparison_offering(offering)))
    if not result["changed"]:
        lines.append(copy["unchanged"])
    return "\n".join(lines)


def _model_comparison_value(record: dict[str, Any]) -> str:
    state = record.get("state", "known")
    if state == "not_applicable":
        return _not_applicable_value(record.get("not_applicable_reason"))
    if state != "known" or record["value"] is None:
        return "unknown" if state in {"known", "unknown"} else f"unknown ({state})"
    shown = json.dumps(record["value"], ensure_ascii=False)
    if record.get("unit"):
        shown += f" {record['unit']}"
    if record.get("interval") is not None:
        shown += f" [interval: {json.dumps(record['interval'])}]"
    if record.get("n") is not None:
        shown += f" [n: {record['n']}]"
    if record.get("record_id"):
        shown += f" [record: {record['record_id']}]"
    if record.get("source_ids"):
        shown += f" [sources: {', '.join(record['source_ids'])}]"
    if (record.get("citation") or {}).get("status") == "cited":
        shown += " [Cited, not machine-verified]"
    return shown


def _model_comparison_text(body: dict[str, Any]) -> str:
    models = body["models"]
    if not isinstance(models, list) or not 2 <= len(models) <= 4:
        raise ValueError("Expected 2 to 4 compared models")
    rows: dict[str, list[list[str]]] = {}

    def add(label: str, column: int, value: str) -> None:
        rows.setdefault(label, [[] for _ in models])[column].append(value)

    for column, model in enumerate(models):
        add("lifecycle", column, model["lifecycle"])
        for fact in model["facts"]:
            add(fact["facet"], column, _model_comparison_value(fact))
        for offering in model["offerings"]:
            ref = offering["offering"]
            details = ", ".join(
                f"{key}={ref[key]}"
                for key in ("provider", "region", "tier")
                if ref.get(key) is not None
            )
            add(f"offering ({details})", column, "available")
            for fact in offering["facts"]:
                add(f"{fact['facet']} ({details})", column, _model_comparison_value(fact))
        for evidence in model["evidence"]:
            qualifiers = ", ".join(
                f"{key}={evidence[key]}"
                for key in ("version", "subcategory", "effort", "harness", "measured_by", "date")
                if evidence.get(key) is not None
            )
            label = evidence["benchmark"] + (f" ({qualifiers})" if qualifiers else "")
            add(label, column, _model_comparison_value(evidence))

    def table_row(cells: list[str]) -> str:
        escaped = (cell.replace("|", "\\|").replace("\n", " ") for cell in cells)
        return "| " + " | ".join(escaped) + " |"

    lines = [
        f"Model comparison: {body['snapshot']}",
        table_row(["Fact or evidence", *(model["model"] for model in models)]),
        table_row(["---"] * (len(models) + 1)),
    ]
    for label, columns in rows.items():
        lines.append(table_row([label, *("; ".join(values) or "not shown" for values in columns)]))
    lines.append(
        "Omitted: " + ", ".join(
            f"{kind}={body['omitted'][kind]}" for kind in ("facts", "offerings", "evidence")
        )
    )
    if body["sources"]:
        lines.append("Sources:")
        lines.extend(f"  {source['id']}: {source['url']}" for source in body["sources"])
    return "\n".join(lines)


@app.command(
    "compare",
    cls=RecoveryCommand,
    help="Compare 2 to 4 named models with POST /v1/compare-models. "
    "Model IDs cannot be combined with --spec, --template or --to. " + HELP["compare"],
)
def compare(
    ctx: typer.Context,
    models: list[str] | None = typer.Argument(None, help="2 to 4 distinct lab/model IDs."),
    spec: str | None = typer.Option(None, "--spec", help=HELP["spec"]),
    template: str | None = typer.Option(None, "--template", help=HELP["template"]),
    to: str | None = typer.Option(None, "--to", help=HELP["to"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    if not models and to is None:
        _usage(ctx)
    client = Client(auth.require_key())
    if models:
        if spec is not None or template is not None or to is not None:
            _usage(ctx)
        if (
            not 2 <= len(models) <= 4
            or len(set(models)) != len(models)
            or any(
                len(model) > 128
                or re.fullmatch(r"[a-z0-9][a-z0-9._-]*/[a-z0-9][a-z0-9._-]*", model) is None
                for model in models
            )
        ):
            raise ClientError(
                "invalid_compare_models",
                body={
                    "error": {
                        "code": "invalid_compare_models",
                        "message": "Choose 2 to 4 distinct lowercase lab/model IDs, "
                        "at most 128 characters each.",
                    }
                },
                extra_next=["Run modelspec compare LAB/MODEL LAB/MODEL [LAB/MODEL LAB/MODEL]."],
            )
        _response(
            ctx,
            client,
            client.request("POST", "/v1/compare-models", body={"models": models}),
            as_json,
            human_renderer=_model_comparison_text,
        )
        return
    if re.fullmatch(r"snap_[A-Za-z0-9:._-]+", to) is None:
        raise ClientError("invalid_compare_to", extra_next=[TEXT["compare_to_next"]])
    body = {"compare_to": to, "spec": _spec_body(client, spec, template)}
    _response(
        ctx,
        client,
        client.request("POST", "/v1/compare", body=body),
        as_json,
        human_renderer=_comparison_text,
    )


@app.command("vocab", cls=RecoveryCommand, help=HELP["vocab"])
def vocab(
    ctx: typer.Context,
    section: str | None = typer.Argument(None, help=HELP["section"]),
    section_option: str | None = typer.Option(None, "--section", help=HELP["section"]),
    search: str | None = typer.Option(None, "--search", help=HELP["search"]),
    id_: str | None = typer.Option(None, "--id", help=HELP["id"]),
    ids: list[str] | None = typer.Option(None, "--ids", help=HELP["ids"]),
    detail: str | None = typer.Option(None, "--detail", help=HELP["detail"]),
    offset: int | None = typer.Option(None, "--offset", help=HELP["offset"]),
    limit: int | None = typer.Option(None, "--limit", help=HELP["limit"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    client = Client(auth.require_key())
    ids = [part for value in ids or [] for part in value.split(",")]
    if (
        (section is not None and section_option is not None)
        or len(ids) > 100
        or detail not in (None, "compact", "full")
        or (offset is not None and offset < 0)
        or (limit is not None and not 1 <= limit <= 20)
    ):
        raise ClientError("invalid_vocabulary", recovery="spec")
    params = {"section": section or section_option or "starter"}
    params.update(
        {
            key: value
            for key, value in (
                ("search", search),
                ("id", id_),
                ("ids", ",".join(ids) if ids else None),
                ("detail", detail),
                ("offset", offset),
                ("limit", limit),
            )
            if value is not None
        }
    )
    _response(ctx, client, client.request("GET", "/v1/vocabulary", params=params), as_json)


@app.command("feedback", cls=RecoveryCommand, help=HELP["feedback"])
def feedback(
    ctx: typer.Context,
    decision_id: str | None = typer.Argument(None, help=HELP["decision_id"]),
    rating: str = typer.Option(..., "--rating", help=HELP["rating"]),
    note: str | None = typer.Option(None, "--note", help=HELP["note"]),
    trying_to_decide: str | None = typer.Option(None, "--trying-to-decide", help=HELP["trying"]),
    template: str | None = typer.Option(None, "--template", help=HELP["feedback_template"]),
    as_json: bool = typer.Option(False, "--json", help=HELP["json"]),
) -> None:
    client = Client(auth.require_key())
    body = {"rating": rating, "client": "cli"}
    body.update(
        {
            key: value
            for key, value in (
                ("decision_id", decision_id),
                ("note", note),
                ("trying_to_decide", trying_to_decide),
                ("template", template),
            )
            if value is not None
        }
    )
    schema = json.loads(
        files(__package__).joinpath("feedback.schema.json").read_text(encoding="utf-8")
    )
    if list(Draft202012Validator(schema).iter_errors(body)):
        raise ClientError("invalid_feedback", recovery="usage")
    _response(
        ctx, client, client.request("POST", "/v1/feedback", body=body, feedback=True), as_json
    )


if __name__ == "__main__":
    app()
