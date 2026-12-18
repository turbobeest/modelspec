"""MODEL-693: Worker structured JSON logging, CF-Ray propagation, silent-except audit & OPTIONS CORS."""

from __future__ import annotations

import ast
import asyncio
import importlib.util
import io
import json
import logging
import sys
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WORKER_ROOT = REPO_ROOT / "api" / "worker"
WORKER_SRC = WORKER_ROOT / "src"
sys.path.insert(0, str(WORKER_SRC))
sys.path.insert(0, str(REPO_ROOT))
sys.path.insert(0, str(Path(__file__).resolve().parent))

import billing  # noqa: E402
import credits  # noqa: E402
import decide_service  # noqa: E402
import feedback_service  # noqa: E402
import human_gate  # noqa: E402
import outcome_service  # noqa: E402
import telemetry  # noqa: E402
import x402  # noqa: E402
from tests.test_x402 import _Req, _decision_worker, _entry_env, entry  # noqa: F401, E402

SITE_ORIGIN = "https://modelspec.dev"
EVIL_ORIGIN = "https://evil.example"


def _parse_json_lines(text: str) -> list[dict[str, Any]]:
    records = []
    for line in text.splitlines():
        line = line.strip()
        if line:
            records.append(json.loads(line))
    return records


def _caplog_telemetry(caplog: pytest.LogCaptureFixture) -> tuple[list[dict[str, Any]], str]:
    messages = [
        record.getMessage()
        for record in caplog.records
        if record.name == telemetry.LOGGER_NAME
    ]
    return [json.loads(msg) for msg in messages], "\n".join(messages)


def test_structured_json_log_format_and_cf_ray_propagation(caplog, capsys) -> None:
    stream = io.StringIO()
    handler = next(h for h in telemetry.LOGGER.handlers if isinstance(h, telemetry._SafeStderrHandler))
    prev_stream = handler.setStream(stream)
    try:
        with caplog.at_level(logging.INFO, logger=telemetry.LOGGER_NAME):
            with telemetry.request_context(cf_ray="9876543210abcdef-IAD", route="/v1/decide", method="POST"):
                telemetry.log_error(
                    event="upstream_timeout",
                    where="entry.test",
                    exc=TimeoutError("upstream timed out"),
                    error_code="snapshot_unavailable",
                    detail="timed out reading snapshot",
                )
                telemetry.log_request(
                    cf_ray="9876543210abcdef-IAD",
                    route="/v1/decide",
                    method="POST",
                    status=502,
                    latency_ms=42.125,
                    auth_mode="api_key",
                    error_code="snapshot_unavailable",
                )
    finally:
        handler.setStream(prev_stream)

    assert capsys.readouterr().out == ""
    stream_lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert len(stream_lines) == 2
    err_rec, req_rec = [json.loads(line) for line in stream_lines]

    assert err_rec["event"] == "upstream_timeout"
    assert err_rec["level"] == "error"
    assert err_rec["cf_ray"] == "9876543210abcdef-IAD"
    assert err_rec["route"] == "/v1/decide"
    assert err_rec["method"] == "POST"
    assert err_rec["where"] == "entry.test"
    assert err_rec["exc_type"] == "TimeoutError"
    assert err_rec["error_code"] == "snapshot_unavailable"
    assert err_rec["detail"] == "timed out reading snapshot"

    assert req_rec == {
        "auth_mode": "api_key",
        "cf_ray": "9876543210abcdef-IAD",
        "error_code": "snapshot_unavailable",
        "event": "request",
        "latency_ms": 42.12,
        "level": "error",
        "method": "POST",
        "route": "/v1/decide",
        "status": 502,
    }
    cap_records, _ = _caplog_telemetry(caplog)
    assert cap_records == [err_rec, req_rec]


def test_secret_and_pii_redaction_in_telemetry(caplog, capsys) -> None:
    secrets_payload = (
        "Bearer supersecretjwt12345 "
        "live_abc1234567890 "
        "test_xyz9876543210 "
        "sk_live_9999999999 "
        "whsec_abcdef123456 "
        "cus_ABC123456789 "
        "cs_test_1234567890 "
        "fbr_20261214_0123456789abcdef0123456789abcdef "
        "user@example.com "
        "203.0.113.42 "
        "api_key='shortSecret' "
        'token="opaqueSecretVal" '
        'authorization="raw-auth-hdr" '
        "cookie='session=xyz987' "
        "customer_id='cust-4242' "
        "cvc='987' "
        "card_number='4111 1111 1111 1111' "
        "4242-4242-4242-4242 "
        "eyJhbGciOiJIUzI1NiJ9.eyJzdWIiOiIxMjM0NTY3ODkwIn0.signaturepart\n"
        "next-line"
    )
    scrubbed = telemetry.sanitize_detail(secrets_payload, max_len=1000)
    assert scrubbed is not None
    assert "\n" not in scrubbed
    for forbidden in (
        "supersecretjwt12345",
        "live_abc1234567890",
        "test_xyz9876543210",
        "sk_live_9999999999",
        "whsec_abcdef123456",
        "cus_ABC123456789",
        "cs_test_1234567890",
        "fbr_20261214_",
        "user@example.com",
        "203.0.113.42",
        "shortSecret",
        "opaqueSecretVal",
        "raw-auth-hdr",
        "session=xyz987",
        "cust-4242",
        "987",
        "4111 1111 1111 1111",
        "4242-4242-4242-4242",
        "eyJhbGciOiJIUzI1NiJ9",
    ):
        assert forbidden not in scrubbed

    with caplog.at_level(logging.INFO, logger=telemetry.LOGGER_NAME):
        telemetry.log_error(
            event="redaction_check",
            where="test",
            detail=secrets_payload,
        )
    assert capsys.readouterr().out == ""
    records, raw = _caplog_telemetry(caplog)
    assert len(records) == 1
    assert "[REDACTED]" in records[0]["detail"]
    for forbidden in ("live_abc1234567890", "sk_live_9999999999", "cus_ABC123456789", "user@example.com", "shortSecret"):
        assert forbidden not in raw


@pytest.mark.parametrize(
    ("probe", "forbidden"),
    [
        ("{'api_key': 'shortSecret'}", "shortSecret"),
        ('{"api_key": "shortSecret"}', "shortSecret"),
        ("{'x-api-key': 'shortSecret'}", "shortSecret"),
        ("{'customer_id': 'cust-4242'}", "cust-4242"),
        ("{'cvc': '987'}", "987"),
        ("headers={'Cookie': 's=abc'}", "s=abc"),
        ("{'number': '4242424242424242'}", "4242424242424242"),
        ('{"card_number": "4242"}', "4242"),
    ],
)
def test_sanitize_detail_redacts_quoted_mapping_keys_and_bare_number(
    probe: str, forbidden: str
) -> None:
    scrubbed = telemetry.sanitize_detail(probe)
    assert scrubbed is not None
    assert "[REDACTED]" in scrubbed
    assert forbidden not in scrubbed


def test_telemetry_never_raises_even_when_stderr_or_objects_fail(caplog) -> None:
    class BrokenStream:
        def write(self, _data: str) -> int:
            raise OSError("stderr broken")

        def flush(self) -> None:
            raise OSError("flush broken")

    class HostileStr:
        def __str__(self) -> str:
            raise RuntimeError("boom on str")

    class HostileNameMeta(type):
        @property
        def __name__(cls) -> str:
            raise RuntimeError("boom on __name__")

    class HostileExc(Exception, metaclass=HostileNameMeta):
        def __str__(self) -> str:
            raise RuntimeError("boom on exc str")

    hostile_exc = HostileExc()
    handler = next(h for h in telemetry.LOGGER.handlers if isinstance(h, telemetry._SafeStderrHandler))
    prev_stream = handler.setStream(BrokenStream())  # type: ignore[arg-type]
    try:
        # Neither emit, log_request, log_error, log_dead_letter nor helpers may raise.
        assert telemetry.cf_ray_from(object()) is None
        assert telemetry.infer_auth_mode(object(), path="/v1/health") == "anonymous"
        assert telemetry.extract_error_code(500, object()) is None
        with caplog.at_level(logging.INFO, logger=telemetry.LOGGER_NAME):
            telemetry.log_request(
                cf_ray=None,
                route="/v1/health",
                method="GET",
                status=200,
                latency_ms=1.0,
                auth_mode="anonymous",
            )
            telemetry.log_request(
                cf_ray=HostileStr(),  # type: ignore[arg-type]
                route=HostileStr(),  # type: ignore[arg-type]
                method=HostileStr(),  # type: ignore[arg-type]
                status="not-an-int",  # type: ignore[arg-type]
                latency_ms="not-a-float",  # type: ignore[arg-type]
                auth_mode="anonymous",
            )
            telemetry.log_error(event="fail_safe", detail=HostileStr(), exc=hostile_exc)
            telemetry.log_dead_letter(event="fail_safe_dlq", detail=HostileStr(), exc=hostile_exc)
    finally:
        handler.setStream(prev_stream)

    records, _ = _caplog_telemetry(caplog)
    events = {r["event"] for r in records}
    assert {"request", "fail_safe", "fail_safe_dlq"} <= events
    for rec in records:
        if rec["event"] in ("fail_safe", "fail_safe_dlq"):
            assert "exc_type" not in rec
            assert "detail" not in rec


def test_worker_fetch_emits_request_telemetry_and_strips_query_secrets(entry, caplog, capsys) -> None:
    worker = _decision_worker(entry, _entry_env())
    capsys.readouterr()

    req = _Req(
        "/v1/human-status?session_id=cs_live_secret_session_999",
        body=None,
        method="GET",
        headers={
            "origin": SITE_ORIGIN,
            "CF-Ray": "8f1234567890abcd-SJC",
            "Authorization": "Bearer live_verysecretapikey12345",
        },
    )
    with caplog.at_level(logging.INFO, logger=telemetry.LOGGER_NAME):
        response = asyncio.run(worker.fetch(req))
    assert response.status == 200
    assert capsys.readouterr().out == ""
    records, raw = _caplog_telemetry(caplog)
    req_logs = [r for r in records if r["event"] == "request"]
    assert len(req_logs) == 1
    log = req_logs[0]
    assert log["cf_ray"] == "8f1234567890abcd-SJC"
    assert log["route"] == "/v1/human-status"
    assert log["method"] == "GET"
    assert log["status"] == 200
    assert isinstance(log["latency_ms"], (int, float)) and log["latency_ms"] >= 0
    assert log["auth_mode"] == "api_key"
    assert log["error_code"] is None
    assert "cs_live_secret_session_999" not in raw
    assert "live_verysecretapikey12345" not in raw

    # Request with no CF-Ray logs cf_ray=None and extracts error_code on 404.
    caplog.clear()
    unknown = _Req("/v1/does-not-exist", body=None, method="GET", headers={})
    with caplog.at_level(logging.INFO, logger=telemetry.LOGGER_NAME):
        resp_404 = asyncio.run(worker.fetch(unknown))
    assert resp_404.status == 404
    records, _ = _caplog_telemetry(caplog)
    req_404 = [r for r in records if r["event"] == "request"][-1]
    assert req_404["cf_ray"] is None
    assert req_404["route"] == "/v1/does-not-exist"
    assert req_404["status"] == 404
    assert req_404["auth_mode"] == "anonymous"
    assert req_404["error_code"] == "not_found"


def test_human_gate_log_unavailable_emits_structured_json(caplog, capsys) -> None:
    capsys.readouterr()
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        human_gate.log_unavailable("admit", RuntimeError("no_turnstile_secret"))
    assert capsys.readouterr().out == ""
    records, _ = _caplog_telemetry(caplog)
    assert len(records) == 1
    assert records[0]["event"] == "human_gate_unavailable"
    assert records[0]["where"] == "admit"
    assert records[0]["exc_type"] == "RuntimeError"
    assert records[0]["detail"] == "no_turnstile_secret"


def test_human_gate_log_unavailable_never_logs_raw_exc_str_or_raises_on_hostile_str(
    caplog, capsys
) -> None:
    class HostileStrError(Exception):
        def __str__(self) -> str:
            raise AssertionError("str(exc) must never be called by log_unavailable")

    capsys.readouterr()
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        human_gate.log_unavailable(
            "admit",
            RuntimeError("api_key='shortSecret' customer=cus_raw123 card=4111111111111111 cvc=999"),
        )
        human_gate.log_unavailable("status", HostileStrError("not-an-allowlisted-reason"))
    assert capsys.readouterr().out == ""
    records, raw = _caplog_telemetry(caplog)
    assert len(records) == 2
    assert records[0]["exc_type"] == "RuntimeError"
    assert "detail" not in records[0]
    assert records[1]["exc_type"] == "HostileStrError"
    assert "detail" not in records[1]
    for forbidden in ("shortSecret", "cus_raw123", "4111111111111111", "999", "not-an-allowlisted-reason"):
        assert forbidden not in raw


def test_x402_settlement_and_release_failures_emit_structured_telemetry(caplog) -> None:
    class FailingLedger:
        async def commit(self, holder: str, reservation_id: int) -> bool:
            raise ConnectionError("ledger commit timeout")

        async def settlement(self, holder: str, reservation_id: int) -> str:
            raise ConnectionError("ledger settlement timeout")

        async def release(self, holder: str, reservation_id: int) -> None:
            raise ConnectionError("ledger release timeout")

    trace = x402.ChargeTrace()
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        with telemetry.request_context(cf_ray="ray-x402-1", route="/v1/decide", method="POST"):
            status, body = asyncio.run(
                x402._finish_reserved(
                    FailingLedger(),  # type: ignore[arg-type]
                    "holder:secret-must-not-log",
                    42,
                    200,
                    {"ok": True, "result": [1]},
                    trace,
                )
            )
    # Fallback semantics preserved: delivers the already-produced answer.
    assert status == 200
    assert body == {"ok": True, "result": [1]}
    assert "commit_reply_lost" in trace.events
    assert "commit_unconfirmed" in trace.events

    records, raw = _caplog_telemetry(caplog)
    events = [r["event"] for r in records]
    assert "x402_commit_reply_lost" in events
    assert "x402_settlement_confirm_failed" in events
    assert "x402_commit_unconfirmed" in events
    assert "x402_reservation_release_failed" in events
    assert all(r["cf_ray"] == "ray-x402-1" for r in records)
    assert "holder:secret-must-not-log" not in raw


def test_x402_after_commit_failure_emits_dead_letter_and_keeps_answer(caplog) -> None:
    class CommitOkLedger:
        async def commit(self, holder: str, reservation_id: int) -> bool:
            return True

    async def broken_after() -> None:
        raise RuntimeError("stripe meter down")

    trace = x402.ChargeTrace()
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        status, body = asyncio.run(
            x402._finish_reserved(
                CommitOkLedger(),  # type: ignore[arg-type]
                "holder:ok",
                7,
                200,
                {"ok": True, "result": [1]},
                trace,
                after_commit=broken_after,
            )
        )
    assert status == 200
    assert body == {"ok": True, "result": [1]}
    records, _ = _caplog_telemetry(caplog)
    assert any(
        r["event"] == "x402_usage_report_failed" and r["exc_type"] == "RuntimeError"
        for r in records
    )


def test_feedback_counter_write_failure_logs_error_and_records_feedback(caplog) -> None:
    class CounterFailKV:
        def __init__(self) -> None:
            self.stored: dict[str, str] = {}

        async def get(self, key: str) -> str | None:
            return self.stored.get(key)

        async def put(self, key: str, value: str, *, expiration: int | None = None) -> None:
            if key.startswith(feedback_service.LIMIT_PREFIX):
                raise RuntimeError("kv rate limit collision")
            self.stored[key] = value

    kv = CounterFailKV()
    store = feedback_service.Store(enabled=True, kv=kv, pepper=b"p" * 32)
    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        outcome = asyncio.run(
            feedback_service.submit(
                raw=json.dumps({"rating": "reliable", "client": "agent"}).encode("utf-8"),
                address="198.51.100.25",
                origin=SITE_ORIGIN,
                allowed_origins=frozenset({SITE_ORIGIN}),
                store=store,
                now=datetime(2026, 12, 14, 12, 0, tzinfo=UTC),
            )
        )
    assert outcome.status == feedback_service.HTTP_ACCEPTED
    assert outcome.body["recorded"] is True
    records, raw = _caplog_telemetry(caplog)
    wheres = {r.get("where") for r in records if r.get("event") == "feedback_counter_write_failed"}
    assert wheres == {
        "feedback_service.submit.address_counter",
        "feedback_service.submit.global_counter",
    }
    assert "198.51.100.25" not in raw


def test_billing_expect_pack_store_unconfigured_logs_structured_error(caplog) -> None:
    class UnconfiguredLedger:
        async def expect(self, *args: Any, **kwargs: Any) -> None:
            raise credits.StoreNotConfigured("credits binding absent")

    with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
        asyncio.run(
            billing._expect_pack(
                UnconfiguredLedger(),
                "cs_secret_session_id",
                100,
                "pi_secret_payment_intent",
            )
        )
    records, raw = _caplog_telemetry(caplog)
    assert len(records) == 1
    assert records[0]["event"] == "billing_expect_pack_skipped"
    assert records[0]["where"] == "billing._expect_pack"
    assert records[0]["exc_type"] == "StoreNotConfigured"
    assert "cs_secret_session_id" not in raw
    assert "pi_secret_payment_intent" not in raw


def test_decide_service_beyond_limits_emits_structured_telemetry(caplog, monkeypatch) -> None:
    snapshot = SimpleNamespace(
        snapshot_id="snap_0123456789abcdef",
        domain_ids=lambda: (),
        benchmark_ids=lambda: (),
        candidates=lambda: (),
    )
    monkeypatch.setattr(decide_service, "_facets", lambda _snap: {})

    # 1) parse_spec OverflowError / RecursionError path
    def _parse_overflow(*_args: Any, **_kwargs: Any) -> Any:
        raise OverflowError("live_secret_parse_must_not_log")

    monkeypatch.setattr(decide_service.contract, "parse_spec", _parse_overflow)
    with caplog.at_level(logging.ERROR):
        with telemetry.request_context(
            cf_ray="ray-decide-parse", route="/v1/decide", method="POST"
        ):
            status, body = decide_service.decide({"spec_version": 1}, snapshot)

    assert status == 400
    assert body["error"]["code"] == "invalid_spec"
    assert body["error"]["issues"][0]["reason"] == decide_service.UNEVALUABLE_REASON
    assert all(r.name == telemetry.LOGGER_NAME for r in caplog.records)
    records, raw = _caplog_telemetry(caplog)
    assert len(records) == 1
    assert records[0]["event"] == "decide_spec_beyond_limits"
    assert records[0]["where"] == "decide_service.decide.parse_spec"
    assert records[0]["exc_type"] == "OverflowError"
    assert records[0]["error_code"] == "invalid_spec"
    assert records[0]["cf_ray"] == "ray-decide-parse"
    assert records[0]["route"] == "/v1/decide"
    assert records[0]["method"] == "POST"
    assert "detail" not in records[0]
    assert "live_secret_parse_must_not_log" not in raw

    # 2) run_decision RecursionError / OverflowError path
    caplog.clear()
    monkeypatch.setattr(
        decide_service.contract,
        "parse_spec",
        lambda *_args, **_kwargs: SimpleNamespace(snapshot="latest", capabilities={}),
    )

    def _eval_recursion(*_args: Any, **_kwargs: Any) -> Any:
        raise RecursionError("live_secret_eval_must_not_log")

    monkeypatch.setattr(decide_service, "run_decision", _eval_recursion)
    with caplog.at_level(logging.ERROR):
        with telemetry.request_context(cf_ray="ray-decide-eval", route="/v1/decide", method="POST"):
            status, body = decide_service.decide({"spec_version": 1}, snapshot)

    assert status == 400
    assert body["error"]["code"] == "invalid_spec"
    assert body["error"]["issues"][0]["reason"] == decide_service.UNEVALUABLE_REASON
    assert all(r.name == telemetry.LOGGER_NAME for r in caplog.records)
    records, raw = _caplog_telemetry(caplog)
    assert len(records) == 1
    assert records[0]["event"] == "decide_spec_beyond_limits"
    assert records[0]["where"] == "decide_service.decide.run_decision"
    assert records[0]["exc_type"] == "RecursionError"
    assert records[0]["error_code"] == "invalid_spec"
    assert records[0]["cf_ray"] == "ray-decide-eval"
    assert "detail" not in records[0]
    assert "live_secret_eval_must_not_log" not in raw


def test_outcome_service_d1_failures_emit_structured_telemetry(caplog) -> None:
    class FailingDB:
        def __init__(self, fail_on: str) -> None:
            self.fail_on = fail_on

        async def fetch_all(self, _sql: str, _params: tuple[Any, ...] = ()) -> list[dict[str, Any]]:
            if self.fail_on == "fetch_all":
                raise RuntimeError("d1 snapshot read failed live_secret_read")
            return [{"snapshot_id": "snap_0123456789abcdef"}]

        async def execute_batch(self, _statements: list[tuple[str, tuple[Any, ...]]]) -> None:
            if self.fail_on == "execute_batch":
                raise OSError("d1 batch write failed live_secret_write")

        async def execute(self, _sql: str, _params: tuple[Any, ...] = ()) -> int:
            if self.fail_on == "execute":
                raise TimeoutError("d1 delete failed ocr_20261216_deadbeef")
            return 1

    now = datetime(2026, 12, 16, 15, 30, tzinfo=UTC)
    pepper = b"outcome-pepper-secret-0123456789"
    record_payload = {
        "records": [
            {
                "record_version": 1,
                "decision_id": "dec_0123456789abcdef01234567",
                "snapshot": "snap_0123456789abcdef",
                "adopted_model": "anthropic/claude-sonnet-4-6",
                "result": "success",
                "recorded_at": "2026-12-16",
            }
        ]
    }
    raw_post = json.dumps(record_payload).encode("utf-8")
    raw_delete = json.dumps({"receipts": ["ocr_20261216_" + "a" * 32]}).encode("utf-8")
    client_ip = "198.51.100.77"

    cases = (
        (
            "fetch_all",
            "post",
            "outcome_service._verify_snapshots",
            "RuntimeError",
            "live_secret_read",
        ),
        (
            "execute_batch",
            "post",
            "outcome_service.submit.execute_batch",
            "OSError",
            "live_secret_write",
        ),
        (
            "execute",
            "delete",
            "outcome_service.withdraw.execute",
            "TimeoutError",
            "ocr_20261216_deadbeef",
        ),
    )
    for fail_on, action, expected_where, expected_exc, secret_probe in cases:
        outcome_service._memory.clear()
        caplog.clear()
        known = frozenset() if fail_on == "fetch_all" else frozenset({"snap_0123456789abcdef"})
        store = outcome_service.Store(
            enabled=True,
            db=FailingDB(fail_on),
            pepper=pepper,
            known_snapshots=known,
        )
        method = "POST" if action == "post" else "DELETE"
        with caplog.at_level(logging.ERROR, logger=telemetry.LOGGER_NAME):
            with telemetry.request_context(
                cf_ray=f"ray-oc-{fail_on}", route="/v1/outcomes", method=method
            ):
                if action == "post":
                    resp = asyncio.run(
                        outcome_service.submit(
                            raw=raw_post,
                            address=client_ip,
                            origin=SITE_ORIGIN,
                            allowed_origins=frozenset({SITE_ORIGIN}),
                            store=store,
                            now=now,
                        )
                    )
                else:
                    resp = asyncio.run(
                        outcome_service.withdraw(
                            raw=raw_delete,
                            address=client_ip,
                            origin=SITE_ORIGIN,
                            allowed_origins=frozenset({SITE_ORIGIN}),
                            store=store,
                            now=now,
                        )
                    )
        assert resp.status == 503
        assert resp.body["error"]["code"] == "outcome_store_unavailable"
        records, raw_logs = _caplog_telemetry(caplog)
        assert len(records) == 1
        assert records[0]["event"] == "outcome_store_unavailable"
        assert records[0]["where"] == expected_where
        assert records[0]["exc_type"] == expected_exc
        assert records[0]["error_code"] == "outcome_store_unavailable"
        assert records[0]["cf_ray"] == f"ray-oc-{fail_on}"
        assert records[0]["route"] == "/v1/outcomes"
        assert records[0]["method"] == method
        assert "detail" not in records[0]
        assert secret_probe not in raw_logs
        assert client_ip not in raw_logs
        assert "outcome-pepper-secret" not in raw_logs
        assert "a" * 32 not in raw_logs


def test_no_raw_logging_outside_telemetry_in_worker_src() -> None:
    """AST guard: Worker modules outside `telemetry.py` must not import stdlib `logging`."""
    offenders: list[str] = []
    for path in sorted(WORKER_SRC.glob("*.py")):
        if path.name == "telemetry.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "logging" or alias.name.startswith("logging."):
                        offenders.append(f"{path.name}:{node.lineno}")
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                if mod == "logging" or mod.startswith("logging."):
                    offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], f"raw logging imports remain outside telemetry.py: {offenders}"


def test_no_silent_broad_except_or_print_in_worker_src() -> None:
    """AST guard: zero silent broad `except` and zero `print()` across `api/worker/src/*.py`."""
    silent_broad: list[str] = []
    prints: list[str] = []
    for path in sorted(WORKER_SRC.glob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Name)
                and node.func.id == "print"
            ):
                prints.append(f"{path.name}:{node.lineno}")
            if isinstance(node, ast.ExceptHandler):
                is_broad = (
                    node.type is None
                    or (
                        isinstance(node.type, ast.Name)
                        and node.type.id in ("Exception", "BaseException")
                    )
                    or (
                        isinstance(node.type, ast.Tuple)
                        and any(
                            isinstance(elt, ast.Name)
                            and elt.id in ("Exception", "BaseException")
                            for elt in node.type.elts
                        )
                    )
                )
                if not is_broad:
                    continue
                is_silent = all(
                    isinstance(stmt, (ast.Pass, ast.Continue))
                    or (
                        isinstance(stmt, ast.Expr)
                        and isinstance(stmt.value, ast.Constant)
                        and stmt.value.value is Ellipsis
                    )
                    for stmt in node.body
                )
                if is_silent:
                    silent_broad.append(f"{path.name}:{node.lineno}")

    assert prints == [], f"print() calls remain in Worker source: {prints}"
    assert silent_broad == [], f"silent broad except blocks remain in Worker source: {silent_broad}"


def test_no_worker_caller_passes_raw_str_exc_to_telemetry() -> None:
    """AST guard: no caller in `api/worker/src/*.py` may pass `str(...)` to telemetry `detail`."""
    offenders: list[str] = []
    for path in sorted(WORKER_SRC.glob("*.py")):
        if path.name == "telemetry.py":
            continue
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "telemetry"
            ):
                for kw in node.keywords:
                    if kw.arg == "detail" and isinstance(kw.value, ast.Call):
                        if isinstance(kw.value.func, ast.Name) and kw.value.func.id == "str":
                            offenders.append(f"{path.name}:{node.lineno}")
    assert offenders == [], f"telemetry callers must not pass raw str(...): {offenders}"


@pytest.mark.parametrize(
    ("path", "expected_methods", "disallowed_status", "extra_env"),
    [
        # Decision endpoints retain 404 `origin_not_allowed` on disallowed-origin OPTIONS
        # because `api/worker/openapi.yaml` pins `x-transport-error-statuses.origin_not_allowed: 404`
        # (verified against `entry.py` by `tests/test_api_docs.py`).
        ("/v1/decide", "POST, OPTIONS", 404, {}),
        ("/v1/compare", "POST, OPTIONS", 404, {}),
        ("/v1/compare-models", "POST, OPTIONS", 404, {}),
        ("/v1/rank", "POST, OPTIONS", 403, {}),
        ("/v1/policy-check", "POST, OPTIONS", 403, {}),
        ("/v1/hardware-fit", "POST, OPTIONS", 403, {}),
        ("/v1/feedback", "POST, DELETE, OPTIONS", 403, {}),
        ("/v1/vocabulary", "GET, HEAD, OPTIONS", 403, {}),
        ("/v1/visit-token", "POST, OPTIONS", 403, {"VISIT_GATE_ENABLED": "true"}),
        (
            "/v1/decision-link",
            "POST, OPTIONS",
            403,
            {
                "VISIT_GATE_ENABLED": "true",
                "DECISION_LINK_ENABLED": "true",
                "DECISION_LINK_HMAC_KEY": "k" * 32,
            },
        ),
        ("/v1/health", "GET, HEAD, OPTIONS", 403, {}),
        ("/v1/credits", "GET, HEAD, OPTIONS", 403, {}),
        ("/v1/auth-check", "GET, OPTIONS", 403, {}),
        ("/v1/human-status", "GET, OPTIONS", 403, {}),
        ("/v1/billing/checkout", "POST, OPTIONS", 403, {}),
        ("/v1/billing/claim", "GET, POST, OPTIONS", 403, {}),
        ("/v1/billing/rotate", "POST, OPTIONS", 403, {}),
        ("/v1/billing/stripe-webhook", "POST, OPTIONS", 403, {}),
    ],
)
def test_options_cors_preflight_normalized_across_worker_routes(
    monkeypatch,
    path: str,
    expected_methods: str,
    disallowed_status: int,
    extra_env: dict[str, str],
) -> None:
    bundle = SimpleNamespace(
        read=lambda p: b'{"facets":[]}' if p == "/api/decision/vocabulary.json" else None
    )
    monkeypatch.setitem(sys.modules, "bundled_data", bundle)
    module = entry.__wrapped__(monkeypatch)
    worker = _decision_worker(module, _entry_env(**extra_env))

    allowed = asyncio.run(
        worker.fetch(_Req(path, body=None, method="OPTIONS", headers={"origin": SITE_ORIGIN}))
    )
    assert allowed.status == 204
    assert allowed.headers["access-control-allow-origin"] == SITE_ORIGIN
    assert allowed.headers["access-control-allow-methods"] == expected_methods
    assert allowed.headers.get("vary") == "Origin"
    assert allowed.body is None

    disallowed = asyncio.run(
        worker.fetch(_Req(path, body=None, method="OPTIONS", headers={"origin": EVIL_ORIGIN}))
    )
    assert disallowed.status == disallowed_status
    assert "access-control-allow-origin" not in {k.lower() for k in disallowed.headers}


@pytest.mark.parametrize(
    ("path", "enabled_env", "disabled_env"),
    [
        ("/v1/signals", {"SIGNALS_ENABLED": "true"}, {"SIGNALS_ENABLED": "false"}),
        ("/v1/signals/discovered", {"SIGNALS_ENABLED": "true"}, {"SIGNALS_ENABLED": "false"}),
        ("/v1/signals/pending", {"SIGNALS_ENABLED": "true"}, {"SIGNALS_ENABLED": "false"}),
        ("/v1/signals/ack", {"SIGNALS_ENABLED": "true"}, {"SIGNALS_ENABLED": "false"}),
        (
            "/internal/keys/state",
            {"OPERATOR_KEY_SECRET": "op-secret-fixture-0123456789abcdef"},
            {},
        ),
    ],
)
def test_options_on_machine_only_signals_and_operator_routes_never_exposes_cors(
    monkeypatch,
    path: str,
    enabled_env: dict[str, str],
    disabled_env: dict[str, str],
) -> None:
    module = entry.__wrapped__(monkeypatch)
    enabled_worker = _decision_worker(module, _entry_env(**enabled_env))
    for origin_hdr in ({"origin": SITE_ORIGIN}, {"origin": EVIL_ORIGIN}, {}):
        resp = asyncio.run(
            enabled_worker.fetch(_Req(path, body=None, method="OPTIONS", headers=origin_hdr))
        )
        assert resp.status == 403
        lower_headers = {k.lower() for k in resp.headers}
        assert "access-control-allow-origin" not in lower_headers
        assert "access-control-allow-methods" not in lower_headers
        assert resp.body is None or resp.body == ""

    disabled_worker = _decision_worker(module, _entry_env(**disabled_env))
    resp_off = asyncio.run(
        disabled_worker.fetch(_Req(path, body=None, method="OPTIONS", headers={"origin": SITE_ORIGIN}))
    )
    assert resp_off.status == 404
    assert "access-control-allow-origin" not in {k.lower() for k in resp_off.headers}


def test_bundle_check_includes_telemetry_in_worker_graph() -> None:
    spec = importlib.util.spec_from_file_location("worker_bundle_check_telemetry", WORKER_ROOT / "bundle_check.py")
    assert spec is not None and spec.loader is not None
    checker = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = checker
    spec.loader.exec_module(checker)

    missing, visited = checker.missing_imports(WORKER_SRC)
    assert "telemetry" in visited
    telemetry_missing = [item for item in missing if item.imported_by == "telemetry" or item.module == "telemetry"]
    assert telemetry_missing == []
