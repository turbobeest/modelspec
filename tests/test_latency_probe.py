"""Transport measurements use the wire body and never publish request data."""

import gzip
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from qa import latency_probe as probe


def test_measure_separates_network_phases_and_decoded_bytes(monkeypatch):
    private = "private-test-credential"
    monkeypatch.setenv("MODELSPEC_API_KEY", private)
    raw = b'{"result":"' + b"a" * 1000 + b'"}'
    compressed = gzip.compress(raw)

    def curl(command, **kwargs):
        assert private not in " ".join(command)
        assert "secret-request" not in " ".join(command)
        assert private in kwargs["input"]
        Path(command[command.index("--dump-header") + 1]).write_text(
            "HTTP/1.1 200 Connection established\n\n"
            "HTTP/2 200\nContent-Encoding: gzip\ncf-ray: example-BOS\n"
            'Server-Timing: snapshot;dur=12.3, isolate;desc="cold"\n\n')
        Path(command[command.index("--output") + 1]).write_bytes(compressed)
        return SimpleNamespace(returncode=0, stdout=json.dumps({
            "http_code": 200, "time_namelookup": .01, "time_connect": .03,
            "time_appconnect": .06, "time_starttransfer": .16, "time_total": .18,
        }))

    monkeypatch.setattr(probe.subprocess, "run", curl)
    row = probe.measure("https://api.example.test", {
        "name": "example", "path": "/v1/decide", "method": "POST",
        "body": {"task": "secret-request"}}, encoding="gzip")
    assert row["dns_ms"] == 10
    assert row["connect_ms"] == 20
    assert row["tls_ms"] == 30
    assert row["ttfb_ms"] == 160
    assert row["post_tls_ttfb_ms"] == 100
    assert row["download_ms"] == 20
    assert row["compressed_bytes"] == len(compressed)
    assert row["raw_bytes"] == len(raw)
    assert row["colo"] == "BOS"
    assert row["server_durations_ms"] == {"snapshot": 12.3}
    assert row["isolate_state"] == "cold"
    assert private not in json.dumps(row)
    assert "secret-request" not in json.dumps(row)


def test_keyless_calls_and_http_refusals_remain_visible(monkeypatch):
    monkeypatch.delenv("MODELSPEC_API_KEY", raising=False)

    def curl(command, **kwargs):
        assert "Authorization" not in kwargs["input"]
        Path(command[command.index("--output") + 1]).write_bytes(b"refused")
        return SimpleNamespace(returncode=0, stdout='{"http_code":401,"time_total":0.1}')

    monkeypatch.setattr(probe.subprocess, "run", curl)
    row = probe.measure("https://api.example.test", {"path": "/v1/rank"}, encoding="identity")
    assert probe.summarise([row])["statuses"] == {"401": 1}
    assert row["raw_bytes"] == row["compressed_bytes"] == 7


@pytest.mark.parametrize("path", ["//evil.example/a", "/v1/rank?secret=x", "/v1/rank#secret"])
def test_manifests_cannot_change_origin_or_publish_queries(path):
    with pytest.raises(ValueError):
        probe.validate_shapes([{"name": "shape-01", "path": path}])


def test_percentiles_retain_first_call_and_report_warm_separately():
    base = {"curl_exit": 0, "status": 200, "colo": "BOS", "content_encoding": "br"}
    keys = ("dns_ms", "connect_ms", "tls_ms", "ttfb_ms", "total_ms", "post_tls_ttfb_ms",
            "download_ms", "compressed_bytes", "raw_bytes")
    rows = [{**base, **dict.fromkeys(keys, n)} for n in (1000, 10, 20, 30)]
    for row, state in zip(rows, ("cold", "warm", "cold", "warm")):
        row["isolate_state"] = state
    summary = probe.summarise(rows)
    assert summary["first_total_ms"] == 1000
    assert summary["total_ms"] == {"p50": 25, "p95": 1000}
    assert summary["warm_total_ms"] == {"p50": 20, "p95": 30}
    assert summary["isolate_states"] == {
        "cold": {"calls": 2, "ttfb_ms": {"p50": 510, "p95": 1000}},
        "warm": {"calls": 2, "ttfb_ms": {"p50": 20, "p95": 30}},
    }


def test_command_without_a_key_skips_before_curl_and_writes_a_skip_report(
        monkeypatch, tmp_path, capsys):
    monkeypatch.delenv("MODELSPEC_API_KEY", raising=False)
    output = tmp_path / "latency.json"
    monkeypatch.setattr(probe.subprocess, "run", lambda *a, **kw: pytest.fail("keyless latency HTTP"))
    monkeypatch.setattr("sys.argv", ["latency_probe.py", "--count", "1", "--output", str(output)])
    assert probe.main() == 0
    assert "skipped: no key" in capsys.readouterr().out
    assert json.loads(output.read_text()) == {
        "origin": "https://api.modelspec.dev", "status": "skipped", "reason": "no key", "shapes": [],
    }


@pytest.mark.parametrize(
    "count, encoding, ok",
    [
        ("30", "br, gzip", True),
        ("1", "gzip", True),
        ("100", "identity", True),
        ("0", "gzip", False),
        ("101", "gzip", False),
        ("1000", "gzip", False),
        ("010", "gzip", False),
        ("-1", "gzip", False),
        ("", "gzip", False),
        (" 30", "gzip", False),
        ("30 ", "gzip", False),
        ("3e1", "gzip", False),
        ("30\n31", "gzip", False),
        ("x", "gzip", False),
        ("99999999999999999999", "gzip", False),
        ("30", "br", False),
        ("30", "", False),
        ("30", "gzip, identity", False),
    ],
)
def test_the_dispatch_inputs_are_validated_before_the_key_step(count, encoding, ok):
    """MODEL-592: the step that holds the key never runs on a bad dispatch value."""
    import subprocess

    import yaml

    workflow = yaml.safe_load((Path(__file__).resolve().parent.parent
                               / ".github/workflows/latency-probe.yml").read_text())
    steps = workflow["jobs"]["probe"]["steps"]
    step = next(s for s in steps if s.get("id") == "validate-inputs")
    key_step = next(s for s in steps if "secrets." in json.dumps(s.get("env", {})))
    assert steps.index(step) < steps.index(key_step)
    # The script checks the same variables, from the same inputs, that the key step reads.
    bound = {"PROBE_COUNT": "${{ inputs.count }}", "PROBE_ENCODING": "${{ inputs.encoding }}"}
    assert step["env"] == bound
    assert {k: key_step["env"][k] for k in bound} == bound
    # GitHub runs a step with no shell as `bash -e {0}`.
    result = subprocess.run(["bash", "-e", "-c", step["run"]], capture_output=True, text=True,
                            env={"PATH": "/usr/bin:/bin", "PROBE_COUNT": count,
                                 "PROBE_ENCODING": encoding})
    assert (result.returncode == 0) is ok, result.stderr
