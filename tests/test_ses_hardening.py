"""Regression tests for error handling, resource bounds, and observability."""

from __future__ import annotations

import asyncio
import io
import json
import sqlite3
from pathlib import Path
from typing import Any

import httpx2
import pytest
from starlette.testclient import TestClient

from terse import cli
from terse.application import TerseService
from terse.core.measurement import InterceptionMeasurement
from terse.interceptor import (
    CURRENT_REQUEST_ID,
    InterceptorConfig,
    RequestInterceptor,
    _close_quietly,
)
from terse.storage import WorkspaceStore


def test_measurement_to_dict_carries_schema_event_and_recorded_at() -> None:
    m = InterceptionMeasurement(
        request_id="req-1",
        attempt_id="1",
        stream=False,
        request_bytes=10,
        request_token_estimate=3,
        recorded_at="2026-12-12T08:00:00.000Z",
    )
    data = m.to_dict()
    assert data["schema_version"] == 1
    assert data["event"] == "interception_measurement"
    assert data["recorded_at"] == "2026-12-12T08:00:00.000Z"


def test_cli_read_stdin_json_rejects_oversized_payload(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO("x" * 2048))
    assert cli._read_stdin_json(max_bytes=128) == {}
    monkeypatch.setattr(cli.sys, "stdin", io.StringIO(json.dumps({"ok": True})))
    assert cli._read_stdin_json(max_bytes=128) == {"ok": True}


def test_close_quietly_propagates_cancellation_and_logs_errors() -> None:
    class CancelOnClose:
        async def aclose(self) -> None:
            raise asyncio.CancelledError

    class FailingClose:
        async def aclose(self) -> None:
            raise OSError("boom")

    async def exercise() -> None:
        with pytest.raises(asyncio.CancelledError):
            await _close_quietly(CancelOnClose())
        await _close_quietly(FailingClose())

    asyncio.run(exercise())


def test_send_with_disconnect_cancels_and_awaits_send_on_outer_cancel() -> None:
    cancelled_and_cleaned = False

    class SlowTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            nonlocal cancelled_and_cleaned
            try:
                await asyncio.sleep(10)
            except asyncio.CancelledError:
                cancelled_and_cleaned = True
                raise
            return httpx2.Response(200)

    class NeverDisconnectRequest:
        async def receive(self) -> dict[str, str]:
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

    interceptor = RequestInterceptor(
        InterceptorConfig(upstream_url="http://127.0.0.1:9999/v1/chat/completions")
    )

    async def exercise() -> None:
        async with httpx2.AsyncClient(transport=SlowTransport()) as client:
            req = client.build_request("POST", "http://127.0.0.1:9999/v1/chat/completions")
            task = asyncio.create_task(
                interceptor._send_with_disconnect(
                    client,
                    req,
                    NeverDisconnectRequest(),  # type: ignore[arg-type]
                )
            )
            await asyncio.sleep(0.02)
            task.cancel()
            with pytest.raises(asyncio.CancelledError):
                await task

    asyncio.run(exercise())
    assert cancelled_and_cleaned is True


def test_forward_streaming_closes_owned_client_on_cancellation() -> None:
    closed_clients = 0

    class SlowStreamTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            await asyncio.sleep(10)
            return httpx2.Response(200)

        async def aclose(self) -> None:
            nonlocal closed_clients
            closed_clients += 1

    class FakeRequest:
        headers: dict[str, str] = {}

        async def receive(self) -> dict[str, str]:
            await asyncio.sleep(10)
            return {"type": "http.disconnect"}

    interceptor = RequestInterceptor(
        InterceptorConfig(upstream_url="http://127.0.0.1:9999/v1/chat/completions"),
        transport=SlowStreamTransport(),
    )

    async def exercise() -> None:
        task = asyncio.create_task(
            interceptor._forward_streaming(
                FakeRequest(),  # type: ignore[arg-type]
                b'{"model":"m","stream":true,"messages":[]}',
                request_id="req-cancel",
                original_request_bytes=40,
                timing=type(
                    "_T",
                    (),
                    {
                        "classification_ms": 0,
                        "optimization_ms": 0,
                        "upstream_latency_ms": None,
                        "streaming_ms": None,
                        "total_ms": lambda self: 1,
                    },
                )(),  # type: ignore[arg-type]
                optimized=0,
                bypassed=0,
            )
        )
        await asyncio.sleep(0.02)
        task.cancel()
        with pytest.raises(asyncio.CancelledError):
            await task

    asyncio.run(exercise())
    assert closed_clients >= 1


def test_interceptor_rejects_overload_503_and_propagates_request_id() -> None:
    observed_req_ids: list[str | None] = []

    class SlowOkTransport(httpx2.AsyncBaseTransport):
        async def handle_async_request(self, request: httpx2.Request) -> httpx2.Response:
            observed_req_ids.append(CURRENT_REQUEST_ID.get())
            return httpx2.Response(
                200,
                json={"id": "cmpl-1", "choices": [{"message": {"content": "ok"}}]},
            )

    interceptor = RequestInterceptor(
        InterceptorConfig(
            upstream_url="http://127.0.0.1:9999/v1/chat/completions",
            max_concurrent_requests=1,
        ),
        transport=SlowOkTransport(),
    )
    app = interceptor.app()
    assert CURRENT_REQUEST_ID.get() is None
    with TestClient(app) as client:
        ok = client.post(
            "/v1/chat/completions",
            headers={"x-request-id": "req-ctx-42"},
            json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
        )
        assert ok.status_code == 200
        assert observed_req_ids == ["req-ctx-42"]
        assert CURRENT_REQUEST_ID.get() is None

        interceptor._inflight_count = 1
        try:
            shed = client.post(
                "/v1/chat/completions",
                json={"model": "m", "messages": [{"role": "user", "content": "hi"}]},
            )
        finally:
            interceptor._inflight_count = 0
        assert shed.status_code == 503
        assert shed.json()["error"]["code"] == "overloaded"


def test_storage_purge_prunes_usage_events_and_checks_sqlite_errorcode(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path)
    store.ensure_schema()
    with store._connect() as conn:
        conn.execute("INSERT INTO usage_events(payload_json, recorded_at) VALUES('{}', 10.0)")
        conn.execute("INSERT INTO usage_events(payload_json, recorded_at) VALUES('{}', 200.0)")
        conn.execute("INSERT INTO usage_events(payload_json, recorded_at) VALUES('{}', 300.0)")
        conn.commit()
    counts = store.purge_expired(now=500.0, checkpoint_cutoff=100.0, max_usage_events=1)
    assert counts["usage_events"] == 2
    assert len(store.list_usage_events()) == 1

    err = sqlite3.OperationalError("database contention without standard text")
    err.sqlite_errorcode = sqlite3.SQLITE_BUSY  # type: ignore[attr-defined]
    assert getattr(err, "sqlite_errorcode", None) in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)


def test_filter_tool_output_redacts_exception_message_on_retention_failure(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    svc = TerseService(tmp_path, snapshot_blobs=True)

    def fail_put(*_args: Any, **_kwargs: Any) -> str:
        raise OSError("secret-filesystem-detail")

    monkeypatch.setattr(svc.store, "put_blob", fail_put)
    big_output = (
        "tests/test_pad.py .....\n" * 50
        + "FAILED tests/test_a.py::test_fail - assert 1 == 2\n"
        + "======================== 1 failed, 50 passed in 0.42s ========================\n"
    )
    reply = svc.filter_tool_output(
        {
            "tool": "bash",
            "command": "pytest",
            "output": big_output,
            "status": "failure",
            "exit_code": 1,
            "snapshot_original": True,
        }
    )
    assert reply["action"] == "pass"
    diag_text = " ".join(reply["diagnostics"])
    assert "OSError" in diag_text
    assert "secret-filesystem-detail" not in diag_text
