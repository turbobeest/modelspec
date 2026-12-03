"""MODEL-597: deploy smokes retry a request that got no HTTP response, and nothing else.

The riskiest rule: a retry must never turn a real failure into a pass. Any HTTP
response, right or wrong, is final; only transport errors (no response at all)
are tried again, a bounded number of times.
"""
from __future__ import annotations

import http.client
import importlib.util
import io
import json
import os
import shutil
import ssl
import subprocess
import urllib.error
from pathlib import Path
from urllib.parse import urlparse

import pytest
import yaml

from api.worker import openapi
from pipeline import live, public_data, transport_retry
from pipeline.transport_retry import TRIES, is_transport_error, open_with_retry, response_arrived

ROOT = Path(__file__).resolve().parents[1]
module_spec = importlib.util.spec_from_file_location(
    "private_rank_smoke_retry", ROOT / ".github/scripts/check_private_rank.py")
private_rank = importlib.util.module_from_spec(module_spec)
module_spec.loader.exec_module(private_rank)


class Response(io.BytesIO):
    def __init__(self, status, body, headers=None):
        super().__init__(json.dumps(body).encode() if not isinstance(body, bytes) else body)
        self.status = self.code = status
        self.headers = headers or {}


def http_error(url, status, body=b"{}"):
    return urllib.error.HTTPError(url, status, "x", {}, io.BytesIO(body))


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setitem(transport_retry._run, "retries", 0)
    monkeypatch.setattr(transport_retry, "RUN_RETRIES", 1000)
    slept = []
    monkeypatch.setattr(transport_retry.time, "sleep", slept.append)
    return slept


# The helper ---------------------------------------------------------------

@pytest.mark.parametrize("error,transport", [
    (urllib.error.URLError("refused"), True),
    (urllib.error.URLError(TimeoutError("TLS handshake timed out")), True),
    (TimeoutError("timed out"), True),
    (ConnectionResetError(), True),
    (ConnectionRefusedError(), True),
    (ssl.SSLError("handshake"), True),
    (http.client.RemoteDisconnected("closed"), True),
    (urllib.error.HTTPError("u", 500, "x", {}, None), False),
    (urllib.error.HTTPError("u", 503, "x", {}, None), False),
    (urllib.error.HTTPError("u", 404, "x", {}, None), False),
    (http.client.IncompleteRead(b""), False),
    (http.client.BadStatusLine("x"), False),
    (OSError("other"), False),
    (ValueError("bad"), False),
])
def test_only_errors_without_an_http_response_count_as_transport(error, transport):
    assert is_transport_error(error) is transport


def test_a_transient_transport_error_is_retried_then_passes(no_sleep):
    outcomes = [urllib.error.URLError("reset"), TimeoutError("tls"), "ok"]
    logs = []

    def opener():
        outcome = outcomes.pop(0)
        if isinstance(outcome, BaseException):
            raise outcome
        return outcome

    assert open_with_retry(opener, "path=/v1/x", log=logs.append) == "ok"
    assert len(logs) == 2 and all("transport retry" in line for line in logs)
    assert "path=/v1/x" in logs[0] and "category=URLError" in logs[0]
    assert no_sleep == list(transport_retry.BACKOFF)


@pytest.mark.parametrize("status", [400, 401, 404, 429, 500, 502, 503, 522])
def test_any_http_status_is_final_with_no_retry(status, no_sleep):
    calls = []

    def opener():
        calls.append(1)
        raise http_error("https://h/v1/x", status)

    with pytest.raises(urllib.error.HTTPError):
        open_with_retry(opener, "path=/v1/x", log=lambda _: None)
    assert len(calls) == 1 and no_sleep == []


def test_retries_exhausted_fails_with_the_transport_error(no_sleep):
    calls = []

    def opener():
        calls.append(1)
        raise urllib.error.URLError("down")

    logs = []
    with pytest.raises(urllib.error.URLError):
        open_with_retry(opener, "path=/v1/x", log=logs.append)
    assert len(calls) == TRIES == 3
    assert len(no_sleep) == TRIES - 1
    assert "still failing after 3 tries" in logs[-1]


def test_the_retry_logs_never_carry_exception_text():
    secret = "token-in-an-exception-message"
    logs = []

    def opener():
        raise urllib.error.URLError(secret)

    with pytest.raises(urllib.error.URLError):
        open_with_retry(opener, "path=/v1/x", log=logs.append)
    assert logs and all(secret not in line for line in logs)


# The private Worker smoke (check_private_rank.py) --------------------------

def scripted_urlopen(monkeypatch, script):
    """Each path answers from its own list: an exception, or (status, body)."""
    calls = []

    def request(req, timeout):
        path = urlparse(req.full_url).path
        calls.append(path)
        step = script[path].pop(0) if len(script[path]) > 1 else script[path][0]
        if isinstance(step, BaseException):
            raise step
        status, body = step
        if status >= 400:
            raise http_error(req.full_url, status, json.dumps(body).encode())
        return Response(status, body)

    monkeypatch.setattr(urllib.request, "urlopen", request)
    return calls


def test_private_probe_retries_a_dropped_request_then_reads_the_answer(monkeypatch):
    calls = scripted_urlopen(monkeypatch, {"/v1/vocabulary": [
        urllib.error.URLError("reset"), (200, {"facets": []})]})
    assert private_rank.probe("h.example", "/v1/vocabulary") == (200, {"facets": []})
    assert calls == ["/v1/vocabulary"] * 2


def test_private_probe_takes_a_wrong_status_at_once(monkeypatch):
    calls = scripted_urlopen(monkeypatch, {"/v1/vocabulary": [(503, {"error": "x"})]})
    assert private_rank.probe("h.example", "/v1/vocabulary")[0] == 503
    assert calls == ["/v1/vocabulary"]


def test_private_probe_reports_status_0_after_the_retries(monkeypatch, capsys):
    calls = scripted_urlopen(monkeypatch, {"/v1/vocabulary": [urllib.error.URLError("down")]})
    assert private_rank.probe("h.example", "/v1/vocabulary") == (0, None)
    assert len(calls) == TRIES
    assert "category=URLError" in capsys.readouterr().out


def test_private_health_poll_is_not_retried_inside(monkeypatch):
    calls = scripted_urlopen(monkeypatch, {"/v1/health": [urllib.error.URLError("down")]})
    assert private_rank.probe("h.example", "/v1/health", retry=False) == (0, None)
    assert calls == ["/v1/health"]


def test_private_smoke_fails_on_a_wrong_status_even_after_a_transport_retry(monkeypatch, tmp_path):
    config = tmp_path / "api/worker/wrangler.jsonc"
    config.parent.mkdir(parents=True)
    config.write_text(json.dumps({"vars": {"ACCESS_ENFORCED": "false"}}))
    monkeypatch.setattr(private_rank, "ROOT", tmp_path)
    monkeypatch.delenv("MODELSPEC_SMOKE_API_KEY", raising=False)
    ok = (200, {"result": []})
    calls = scripted_urlopen(monkeypatch, {
        "/v1/health": [(200, {"service_commit": "sha", "export_loaded": True})],
        "/v1/rank": [urllib.error.URLError("reset"), ok],
        "/v1/policy-check": [(500, {"error": "boom"})],
        "/v1/decide": [ok], "/v1/vocabulary": [ok],
    })
    with pytest.raises(SystemExit, match="path=/v1/policy-check; status=500"):
        private_rank.main(["--host", "h.example", "--commit", "sha"])
    assert calls.count("/v1/rank") == 2 and calls.count("/v1/policy-check") == 1


# The OpenAPI probe ----------------------------------------------------------

def health_spec():
    return {"security": [], "paths": {"/v1/health": {"get": {"responses": {
        "200": {"content": {"application/json": {"schema": {"type": "object"}}}},
    }}}}}


@pytest.fixture
def unenforced(monkeypatch):
    monkeypatch.setattr(openapi, "access_enforced", lambda: False)
    monkeypatch.delenv("MODELSPEC_SMOKE_API_KEY", raising=False)


def test_openapi_probe_retries_a_tls_timeout_then_passes(monkeypatch, unenforced):
    calls = scripted_urlopen(monkeypatch, {"/v1/health": [
        urllib.error.URLError(TimeoutError("TLS handshake timed out")), (200, {"ok": True})]})
    assert openapi.probe("https://h.example", health_spec()) == 0
    assert calls == ["/v1/health"] * 2


def test_openapi_probe_fails_a_wrong_status_without_retry(monkeypatch, unenforced):
    calls = scripted_urlopen(monkeypatch, {"/v1/health": [(500, {"error": "x"})]})
    assert openapi.probe("https://h.example", health_spec()) == 1
    assert calls == ["/v1/health"]


def test_openapi_probe_fails_once_retries_are_exhausted(monkeypatch, unenforced):
    calls = scripted_urlopen(monkeypatch, {"/v1/health": [urllib.error.URLError("down")]})
    assert openapi.probe("https://h.example", health_spec()) == 1
    assert calls == ["/v1/health"] * TRIES


# The sites smoke (deploy-sites.yml) -----------------------------------------

def test_live_and_public_data_smokes_do_not_retry_a_status(monkeypatch):
    calls = []

    def request(req, timeout):
        calls.append(req.full_url)
        raise http_error(req.full_url, 503)

    monkeypatch.setattr(urllib.request, "urlopen", request)
    failed = live.smoke("https://site.example")
    assert failed and len(calls) == len(set(calls))
    calls.clear()
    failed = public_data.smoke("https://site.example")
    assert failed and len(calls) == len(set(calls))


def test_live_smoke_retries_a_dropped_request(monkeypatch):
    seen = {}

    def request(req, timeout):
        seen[req.full_url] = seen.get(req.full_url, 0) + 1
        if seen[req.full_url] == 1:
            raise urllib.error.URLError("reset")
        return Response(200, b"body", {"Content-Type": "text/plain"})

    monkeypatch.setattr(urllib.request, "urlopen", request)
    live.smoke("https://site.example")
    assert seen and set(seen.values()) == {2}


def test_live_smoke_reports_an_outage_as_status_0_without_exception_text(monkeypatch, capsys):
    calls = []

    def request(req, timeout):
        calls.append(req.full_url)
        raise urllib.error.URLError("secret-detail")

    monkeypatch.setattr(urllib.request, "urlopen", request)
    failed = live.smoke("https://site.example")
    assert failed and all(line.endswith(": 0") for line in failed)
    assert len(calls) == TRIES * len(set(calls))
    assert "secret-detail" not in capsys.readouterr().out + "".join(failed)


def test_openapi_failure_names_the_class_not_the_text(monkeypatch, unenforced, capsys):
    scripted_urlopen(monkeypatch, {"/v1/health": [urllib.error.URLError("secret-detail")]})
    assert openapi.probe("https://h.example", health_spec()) == 1
    out = capsys.readouterr().out
    assert "no HTTP response (URLError)" in out and "secret-detail" not in out


# The curl probe in rank-api.yml ---------------------------------------------

def smoke_probe_function() -> str:
    workflow = yaml.safe_load((ROOT / ".github/workflows/rank-api.yml").read_text())
    run = next(step["run"] for step in workflow["jobs"]["deploy"]["steps"]
               if step.get("name") == "Smoke-test api.modelspec.dev")
    start = run.index("probe_tries=3\n")
    end = run.index("\n}\n", start) + 3
    return run[start:end]


FAKE_CURL = """#!/usr/bin/env bash
# Answers from $SCRIPT, one line per call: "<exit code> <http code>".
n=$(cat "$COUNT" 2>/dev/null || echo 0); n=$((n + 1)); echo "$n" > "$COUNT"
line=$(sed -n "${n}p" "$SCRIPT"); [ -n "$line" ] || line=$(tail -n 1 "$SCRIPT")
set -- $line
printf '%s' "$2"
exit "$1"
"""


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
@pytest.mark.parametrize("script,tries,status,calls,retries", [
    (["7 000", "0 200"], 3, "200", 2, 1),        # transient: retried, passes
    (["0 503"], 3, "503", 1, 0),                 # a wrong status: final at once
    (["0 522"], 3, "522", 1, 0),
    (["28 200"], 3, "000", 1, 0),                # a response then a failure: not retried
    (["7 000"], 3, "000", 3, 2),                 # exhausted: still status 000
    (["7 000"], 1, "000", 1, 0),                 # the health poll: one try
    (["2 000"], 3, "000", 1, 0),                 # a local curl failure: not retried
])
def test_workflow_curl_probe_retries_transport_only(tmp_path, script, tries, status, calls, retries):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    tmux = bin_dir / "tmux"
    tmux.write_text("#!/bin/sh\necho TRIPWIRE\nexit 1\n")
    tmux.chmod(0o755)
    (tmp_path / "script").write_text("\n".join(script) + "\n")
    harness = (
        "set -euo pipefail\nsleep() { :; }\nhost=h.example\nauth=()\n"
        + smoke_probe_function()
        + f"probe_tries={tries}\nprobe /v1/vocabulary\necho \"STATUS=$status\"\n"
    )
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "SCRIPT": str(tmp_path / "script"),
           "COUNT": str(tmp_path / "count"), "HOME": str(tmp_path)}
    result = subprocess.run(["bash", "-c", harness], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "TRIPWIRE" not in result.stdout + result.stderr
    assert f"STATUS={status}" in result.stdout
    assert int((tmp_path / "count").read_text()) == calls
    assert result.stdout.count("::warning::transport retry") == retries


# Real sockets on localhost: what urllib does, not what a mock says -----------

import socket
import threading
import urllib.request


def closed_port() -> int:
    with socket.socket() as probe_socket:
        probe_socket.bind(("127.0.0.1", 0))
        return probe_socket.getsockname()[1]


class OneShotServer:
    """Answers each connection with `reply` bytes, then holds it open."""

    def __init__(self, reply: bytes):
        self.reply, self.connections = reply, 0
        self.sock = socket.socket()
        self.sock.bind(("127.0.0.1", 0))
        self.sock.listen(8)
        self.port = self.sock.getsockname()[1]
        self.held: list[socket.socket] = []
        threading.Thread(target=self.serve, daemon=True).start()

    def serve(self):
        while True:
            try:
                conn, _ = self.sock.accept()
            except OSError:
                return
            self.connections += 1
            self.held.append(conn)
            try:
                conn.recv(65536)
                conn.sendall(self.reply)
            except OSError:
                pass

    def close(self):
        for conn in self.held:
            conn.close()
        self.sock.close()


def open_local(url, label="local"):
    calls = []

    def opener():
        calls.append(1)
        return urllib.request.urlopen(url, timeout=0.5)

    return calls, (lambda: open_with_retry(opener, label, log=lambda _: None))


def test_a_status_line_then_a_header_timeout_is_final():
    server = OneShotServer(b"HTTP/1.1 500 Internal Server Error\r\nX-Partial: 1\r\n")
    try:
        calls, run = open_local(f"http://127.0.0.1:{server.port}/v1/rank")
        with pytest.raises(Exception) as caught:
            run()
        assert len(calls) == 1 and server.connections == 1
        assert response_arrived(caught.value) and not is_transport_error(caught.value)
    finally:
        server.close()


def test_a_redirect_whose_target_refuses_is_final():
    target = closed_port()
    server = OneShotServer(
        f"HTTP/1.1 302 Found\r\nLocation: http://127.0.0.1:{target}/x\r\n"
        "Content-Length: 0\r\nConnection: close\r\n\r\n".encode())
    try:
        calls, run = open_local(f"http://127.0.0.1:{server.port}/v1/rank")
        with pytest.raises(urllib.error.URLError):
            run()
        assert len(calls) == 1
    finally:
        server.close()


def test_a_refused_connection_is_retried_until_the_tries_are_spent(no_sleep):
    calls, run = open_local(f"http://127.0.0.1:{closed_port()}/v1/rank")
    with pytest.raises(urllib.error.URLError):
        run()
    assert len(calls) == TRIES and len(no_sleep) == TRIES - 1


def test_a_wrong_status_from_a_real_server_is_final():
    server = OneShotServer(b"HTTP/1.1 503 Busy\r\nContent-Length: 2\r\nConnection: close\r\n\r\n{}")
    try:
        calls, run = open_local(f"http://127.0.0.1:{server.port}/v1/rank")
        with pytest.raises(urllib.error.HTTPError) as caught:
            run()
        assert caught.value.code == 503 and len(calls) == 1
    finally:
        server.close()


def test_no_retry_starts_after_the_time_budget(no_sleep):
    now = [0.0]
    calls = []

    def opener():
        calls.append(1)
        now[0] += 100.0          # each try takes 100 s before it fails
        raise urllib.error.URLError("down")

    with pytest.raises(urllib.error.URLError):
        open_with_retry(opener, "x", budget=150.0, clock=lambda: now[0], log=lambda _: None)
    # The second try starts at 103 s; a third would start past 150 s.
    assert len(calls) == 2 and no_sleep == [3.0]


def test_a_process_makes_at_most_run_retries_in_all(monkeypatch, no_sleep):
    monkeypatch.setattr(transport_retry, "RUN_RETRIES", 3)
    calls = []

    def opener():
        calls.append(1)
        raise urllib.error.URLError("down")

    for _ in range(3):
        with pytest.raises(urllib.error.URLError):
            open_with_retry(opener, "x", log=lambda _: None)
    # 3 retries in all: the first request uses 2, the second 1, the third none.
    assert len(calls) == 3 + 2 + 1 + 0 and len(no_sleep) == 3


def test_a_late_wakeup_does_not_start_a_retry_past_the_budget(no_sleep):
    now = [0.0]
    calls = []

    def opener():
        calls.append(1)
        raise urllib.error.URLError("down")

    def slow_sleep(seconds):
        now[0] += 500.0

    with pytest.raises(urllib.error.URLError):
        open_with_retry(opener, "x", sleep=slow_sleep, clock=lambda: now[0], log=lambda _: None)
    assert len(calls) == 1


@pytest.mark.skipif(shutil.which("bash") is None, reason="needs bash")
def test_workflow_curl_probe_caps_retries_for_the_whole_step(tmp_path):
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    curl = bin_dir / "curl"
    curl.write_text(FAKE_CURL)
    curl.chmod(0o755)
    (tmp_path / "script").write_text("7 000\n")
    harness = ("set -euo pipefail\nsleep() { :; }\nhost=h.example\nauth=()\n"
               + smoke_probe_function()
               + "probe /a; probe /b; probe /c; echo \"STATUS=$status\"\n")
    env = {"PATH": f"{bin_dir}:{os.environ['PATH']}", "SCRIPT": str(tmp_path / "script"),
           "COUNT": str(tmp_path / "count"), "HOME": str(tmp_path)}
    result = subprocess.run(["bash", "-c", harness], cwd=tmp_path, env=env,
                            capture_output=True, text=True, timeout=30)
    assert result.returncode == 0, result.stderr
    assert "STATUS=000" in result.stdout
    assert int((tmp_path / "count").read_text()) == 3 + 2 + 1
    assert result.stdout.count("::warning::transport retry") == 3
