"""Request-interceptor behavior at the ASGI boundary with a mock upstream."""

from __future__ import annotations

import asyncio
import json
import re
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Coroutine
from pathlib import Path
from typing import Any

import httpx2
import pytest

from terse.application import TerseService
from terse.core.optimization import MARKER
from terse.interceptor import CHAT_COMPLETION_PATHS, InterceptorConfig, RequestInterceptor
from terse.storage import WorkspaceStore

Handler = Callable[[httpx2.Request], httpx2.Response | Awaitable[httpx2.Response]]
FakeMessage = dict[str, Any]


# -- fixtures and helpers ----------------------------------------------------
def _pytest_output() -> str:
    lines = [
        "============================= test session starts ==============================",
        "platform linux -- Python 3.12.0, pytest-8.0.0, pluggy-1.5.0",
        "rootdir: /workspace",
        "collected 61 items",
        "",
    ]
    lines += [f"tests/test_mod_{i}.py {'....' * 10} [ 10%]" for i in range(12)]
    lines += [
        "",
        "=================================== FAILURES ===================================",
        "_____________________________ test_b_failure ______________________________",
        "    def test_b_failure():",
        ">       assert compute() == 42",
        "E       AssertionError: expected 42, got 41",
        "",
        "tests/test_b.py:12: AssertionError",
        "========================= 1 failed, 60 passed in 1.23s =========================",
        "exit code: 1",
    ]
    return "\n".join(lines) + "\n"


def _request_payload(tool_content: str) -> dict[str, Any]:
    return {
        "model": "test-model",
        "temperature": 0.2,
        "metadata": {"trace": "keep-me"},
        "tools": [
            {
                "type": "function",
                "function": {"name": "shell", "parameters": {"type": "object"}},
            }
        ],
        "messages": [
            {"role": "system", "content": "You are a test agent."},
            {"role": "user", "content": "Run the tests."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_1",
                        "type": "function",
                        "function": {
                            "name": "shell",
                            "arguments": json.dumps({"command": "pytest -v"}),
                        },
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_1", "name": "shell", "content": tool_content},
            {"role": "tool", "tool_call_id": "call_2", "content": [{"type": "text", "text": "x"}]},
            {"role": "tool", "tool_call_id": "call_3", "content": "plain output without status\n"},
        ],
    }


def _completion_body() -> bytes:
    return json.dumps(
        {
            "id": "chatcmpl-1",
            "object": "chat.completion",
            "choices": [{"message": {"role": "assistant", "content": "done"}}],
            "usage": {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "total_tokens": 110,
                "prompt_tokens_details": {"cached_tokens": 40},
            },
        }
    ).encode("utf-8")


def _app(
    workspace: Path,
    handler: Handler,
    *,
    optimize: bool = False,
    record: bool = True,
    record_decisions: bool = False,
) -> tuple[Any, Path | None]:
    record_path = workspace / "records.jsonl" if record else None
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=workspace,
        optimize=optimize,
        recovery_surface="mcp" if optimize else None,
        record_path=record_path,
        record_decisions=record_decisions,
    )
    return RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app(), record_path


def _records(path: Path | None) -> list[dict[str, Any]]:
    assert path is not None
    if not path.exists():
        return []
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _post(
    app: Any,
    content: bytes,
    *,
    headers: dict[str, str] | None = None,
    stream: bool = False,
) -> tuple[int, dict[str, str], bytes]:
    transport = httpx2.ASGITransport(app=app)
    async with httpx2.AsyncClient(
        transport=transport, base_url="http://interceptor.test"
    ) as client:
        request_headers = {"content-type": "application/json", **(headers or {})}
        if stream:
            async with client.stream(
                "POST", "/v1/chat/completions", content=content, headers=request_headers
            ) as response:
                body = b"".join([chunk async for chunk in response.aiter_bytes()])
                return response.status_code, dict(response.headers), body
        response = await client.post(
            "/v1/chat/completions", content=content, headers=request_headers
        )
        return response.status_code, dict(response.headers), response.content


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def _capturing_handler(
    captured: list[httpx2.Request],
) -> Handler:
    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(request)
        return httpx2.Response(
            200,
            headers={"content-type": "application/json"},
            content=_completion_body(),
        )

    return handler


# -- configuration -----------------------------------------------------------
def test_config_requires_authorized_upstream_and_workspace(tmp_path: Path) -> None:
    assert InterceptorConfig(upstream_url="https://upstream.test/v1").host == "127.0.0.1"
    for bad in ("ftp://upstream.test/v1", "https://user:pass@upstream.test/v1"):
        with pytest.raises(ValueError):
            InterceptorConfig(upstream_url=bad)
    with pytest.raises(ValueError):
        InterceptorConfig(upstream_url="https://upstream.test/v1?x=1")
    with pytest.raises(ValueError):
        InterceptorConfig(upstream_url="https://upstream.test/v1", optimize=True)
    with pytest.raises(ValueError):
        InterceptorConfig(
            upstream_url="https://upstream.test/v1",
            workspace=tmp_path / "missing",
            optimize=True,
        )


def test_only_chat_completion_paths_are_forwarded(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured))
    status, _, _ = _run(_post(app, b"{}", headers={}))
    assert status == 200
    assert len(captured) == 1
    transport = httpx2.ASGITransport(app=app)
    path = "/v1/models"
    assert path not in CHAT_COMPLETION_PATHS

    async def probe() -> int:
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            response = await client.post(path, content=b"{}")
            return response.status_code

    assert _run(probe()) == 404
    assert len(captured) == 1  # unrelated path never reached the upstream


# -- transparent forwarding --------------------------------------------------
def test_disabled_interceptor_forwards_exact_bytes_and_preserves_headers(
    tmp_path: Path,
) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured))
    payload = _request_payload(_pytest_output())
    raw = json.dumps(payload).encode("utf-8")
    status, headers, body = _run(
        _post(
            app,
            raw,
            headers={"authorization": "Bearer secret-value", "x-request-id": "req-1"},
        )
    )
    assert status == 200
    assert body == _completion_body()
    assert headers["content-type"].startswith("application/json")
    forwarded = captured[0]
    assert forwarded.content == raw  # byte-for-byte, no parsing round-trip
    assert forwarded.headers["authorization"] == "Bearer secret-value"
    assert str(forwarded.url) == "https://upstream.test/v1/chat/completions"

    records = _records(tmp_path / "records.jsonl")
    assert len(records) == 1
    record = records[0]
    assert record["optimized_messages"] == 0
    assert record["request_bytes"] == len(raw)
    assert record["original_request_bytes"] == len(raw)
    assert record["request_bytes_reduction"] == 0
    assert record["response_bytes"] == len(_completion_body())
    assert record["provider_usage"]["single_count_total"] == 110
    assert record["verified_task_level_consumption"] is False
    assert "secret-value" not in (tmp_path / "records.jsonl").read_text()
    assert "You are a test agent." not in (tmp_path / "records.jsonl").read_text()


def test_provider_usage_semantics_stay_unknown_without_version_evidence(
    tmp_path: Path,
) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured))
    _run(_post(app, b"{}"))
    usage = _records(tmp_path / "records.jsonl")[0]["provider_usage"]
    assert usage["diagnosis"] == "unverified_semantics"
    assert usage["cached_subset_of_input"] is None
    assert usage["reasoning_subset_of_output"] is None
    # The provider's explicit total is preserved, never replaced by a
    # derived one from unverified components.
    assert usage["total_provenance"] == "provider_supplied"
    assert usage["single_count_total"] == 110


def test_upstream_error_is_propagated_without_retry(tmp_path: Path) -> None:
    calls = 0

    def handler(request: httpx2.Request) -> httpx2.Response:
        nonlocal calls
        calls += 1
        return httpx2.Response(
            429,
            headers={"retry-after": "7", "content-type": "application/json"},
            content=b'{"error": {"message": "rate limited"}}',
        )

    app, _ = _app(tmp_path, handler)
    status, headers, body = _run(_post(app, b'{"model":"m","messages":[]}'))
    assert status == 429
    assert headers["retry-after"] == "7"
    assert body == b'{"error": {"message": "rate limited"}}'
    assert calls == 1
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["status_code"] == 429
    assert record["provider_usage"] is None


def test_connect_failure_maps_to_openai_error_envelope(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        raise httpx2.ConnectError("refused")

    app, _ = _app(tmp_path, handler)
    status, _, body = _run(_post(app, b'{"model":"m","messages":[]}'))
    assert status == 502
    parsed = json.loads(body)
    assert parsed["error"]["type"] == "upstream_error"
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["error"] == "ConnectError"
    assert record["provider_usage"] is None


def test_malformed_json_is_forwarded_unchanged(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    raw = b'{"model": "m", "messages": [}'
    status, _, _ = _run(_post(app, raw))
    assert status == 200
    assert captured[0].content == raw


def test_oversized_request_is_rejected_without_forwarding(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        max_request_bytes=8,
    )
    app = RequestInterceptor(
        config, transport=httpx2.MockTransport(_capturing_handler(captured))
    ).app()
    status, _, body = _run(_post(app, b'{"model": "too large"}'))
    assert status == 413
    assert captured == []
    assert json.loads(body)["error"]["code"] == "request_too_large"


# -- streaming ---------------------------------------------------------------
def test_streaming_is_relayed_unchanged_and_usage_is_observed(tmp_path: Path) -> None:
    chunks = [
        b'data: {"id":"1","choices":[{"delta":{"content":"He"}}]}\n\n',
        b'data: {"id":"1","choices":[{"delta":{"content":"llo"}}]}\n\n',
        b'data: {"id":"1","choices":[],"usage":{"prompt_tokens":12,'
        b'"completion_tokens":3,"total_tokens":15}}\n\n',
        b"data: [DONE]\n\n",
    ]

    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            for chunk in chunks:
                yield chunk

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    status, headers, body = _run(_post(app, payload, stream=True))
    assert status == 200
    assert headers["content-type"].startswith("text/event-stream")
    assert body == b"".join(chunks)
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["stream"] is True
    assert record["response_bytes"] == len(body)
    assert record["provider_usage"]["input_tokens"] == 12
    assert record["provider_usage"]["output_tokens"] == 3
    assert record["provider_usage"]["single_count_total"] == 15


def test_streaming_error_status_is_relayed_as_ordinary_response(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            500, headers={"content-type": "application/json"}, content=b'{"error":"boom"}'
        )

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    status, _, body = _run(_post(app, payload, stream=True))
    assert status == 500
    assert body == b'{"error":"boom"}'


def test_midstream_upstream_error_is_recorded_and_truncates_honestly(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b'data: {"id":"1"}\n\n'
            raise httpx2.ReadError("upstream reset")

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    with pytest.raises(httpx2.ReadError):
        _run(_post(app, payload, stream=True))
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["error"] == "ReadError"
    assert record["stream_outcome"] == "upstream_error"
    assert record["response_bytes"] == len(b'data: {"id":"1"}\n\n')


# -- cancellation ------------------------------------------------------------
def test_client_disconnect_cancels_upstream(tmp_path: Path) -> None:
    started = asyncio.Event()
    cancelled = asyncio.Event()
    sent: list[FakeMessage] = []
    body_sent = False

    async def handler(request: httpx2.Request) -> httpx2.Response:
        started.set()
        try:
            await asyncio.sleep(10)
        except asyncio.CancelledError:
            cancelled.set()
            raise
        return httpx2.Response(200, content=b"{}")

    app, _ = _app(tmp_path, handler)
    body = b'{"model":"m","messages":[]}'

    async def receive() -> FakeMessage:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": body, "more_body": False}
        await started.wait()
        return {"type": "http.disconnect"}

    async def send(message: FakeMessage) -> None:
        sent.append(message)

    async def call() -> None:
        scope: FakeMessage = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "root_path": "",
            "headers": [
                (b"host", b"interceptor.test"),
                (b"content-type", b"application/json"),
            ],
            "client": ("127.0.0.1", 1234),
            "server": ("127.0.0.1", 8765),
        }
        await app(scope, receive, send)

    _run(call())
    assert sent[0]["status"] == 499
    assert cancelled.is_set()
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["error"] == "client_disconnected"


# -- optimization ------------------------------------------------------------
def test_optimization_reuses_filter_and_exact_recovery(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, record_path = _app(tmp_path, _capturing_handler(captured), optimize=True)
    tool_content = _pytest_output()
    payload = _request_payload(tool_content)
    raw = json.dumps(payload).encode()
    status, _, _ = _run(
        _post(
            app,
            raw,
            headers={"authorization": "Bearer secret-value", "x-request-id": "req-1"},
        )
    )
    assert status == 200
    forwarded = json.loads(captured[0].content)
    messages = forwarded["messages"]
    assert messages[0] == payload["messages"][0]
    assert messages[1] == payload["messages"][1]
    assert messages[2] == payload["messages"][2]
    assert messages[4] == payload["messages"][4]  # non-text tool content untouched
    assert forwarded["tools"] == payload["tools"]
    assert forwarded["metadata"] == payload["metadata"]
    assert forwarded["temperature"] == payload["temperature"]
    optimized = messages[3]
    assert optimized["tool_call_id"] == "call_1"
    assert optimized["name"] == "shell"
    assert optimized["content"].startswith(MARKER)

    match = re.search(r"blob:([0-9a-f]{64})", optimized["content"])
    assert match is not None
    recovered = TerseService(tmp_path).recover(f"blob:{match.group(1)}")
    assert recovered.status == "ok"
    assert recovered.text == tool_content

    record = _records(record_path)[0]
    assert record_path is not None
    assert record["optimized_messages"] == 1
    assert record["bypassed_messages"] >= 1
    assert record["request_bytes"] == len(captured[0].content)
    assert record["original_request_bytes"] == len(raw)
    assert record["request_bytes_reduction"] == len(raw) - len(captured[0].content)
    assert record["request_bytes_reduction"] > 0
    assert record["request_token_estimate_reduction"] > 0
    assert record["provider_usage"]["single_count_total"] == 110
    assert "secret-value" not in record_path.read_text()


def test_record_decisions_persists_optimization_events(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True, record_decisions=True)
    _run(_post(app, json.dumps(_request_payload(_pytest_output())).encode()))
    events = WorkspaceStore(tmp_path).list_usage_events(kind="optimization")
    transformed = [
        event
        for event in events
        if event.get("mechanism") == "tool_output_reduction" and event.get("action") == "transform"
    ]
    assert transformed
    assert transformed[0].get("recover_ref")
    assert transformed[0].get("original_sha256")


def test_record_decisions_is_opt_in(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    _run(_post(app, json.dumps(_request_payload(_pytest_output())).encode()))
    assert WorkspaceStore(tmp_path).list_usage_events(kind="optimization") == []


def test_second_pass_never_double_transforms(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    payload = _request_payload(_pytest_output())
    _run(_post(app, json.dumps(payload).encode()))
    first = captured[0].content
    _run(_post(app, first))
    second = captured[1].content
    assert second == first
    first_content = json.loads(first)["messages"][3]["content"]
    second_content = json.loads(second)["messages"][3]["content"]
    assert first_content.startswith(MARKER)
    assert second_content == first_content


def test_unrecognized_tool_output_preserves_original_bytes(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    payload = _request_payload("plain prose output\n" * 100 + "exit code: 0\n")
    raw = json.dumps(payload).encode()
    _run(_post(app, raw))
    assert captured[0].content == raw


def test_optimization_failure_falls_back_to_original(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []

    class BrokenService(TerseService):
        def filter_tool_output(self, payload: dict[str, Any]) -> dict[str, Any]:
            raise RuntimeError("store unavailable")

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        recovery_surface="mcp",
    )
    interceptor = RequestInterceptor(
        config,
        transport=httpx2.MockTransport(_capturing_handler(captured)),
        service=BrokenService(tmp_path),
    )
    raw = json.dumps(_request_payload(_pytest_output())).encode()
    _run(_post(interceptor.app(), raw))
    assert captured[0].content == raw


# -- CLI wiring --------------------------------------------------------------
def test_cli_intercept_wires_configuration(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    from terse import cli

    seen: list[InterceptorConfig] = []
    monkeypatch.setattr("terse.interceptor.run_interceptor", lambda config: seen.append(config))
    code = cli.main(
        [
            "intercept",
            "--upstream",
            "https://upstream.test/v1/chat/completions",
            "--workspace",
            str(tmp_path),
            "--port",
            "0",
            "--record",
            str(tmp_path / "records.jsonl"),
        ]
    )
    assert code == 0
    assert seen[0].port == 0
    assert seen[0].optimize is False
    assert seen[0].record_path == tmp_path / "records.jsonl"

    code = cli.main(
        [
            "intercept",
            "--upstream",
            "https://upstream.test/v1/chat/completions",
            "--workspace",
            str(tmp_path),
            "--optimize",
            "--recovery-surface",
            "mcp",
        ]
    )
    assert code == 0
    assert seen[1].optimize is True
    assert seen[1].recovery_surface == "mcp"


def test_cli_intercept_requires_recovery_surface_for_optimization(tmp_path: Path) -> None:
    from terse import cli

    assert (
        cli.main(
            [
                "intercept",
                "--upstream",
                "https://upstream.test/v1/chat/completions",
                "--workspace",
                str(tmp_path),
                "--optimize",
            ]
        )
        == 2
    )


def test_cli_intercept_rejects_invalid_upstream(tmp_path: Path) -> None:
    from terse import cli

    assert (
        cli.main(["intercept", "--upstream", "ftp://upstream.test", "--workspace", str(tmp_path)])
        == 2
    )


def test_cli_intercept_accepts_record_decisions(tmp_path: Path) -> None:
    from terse import cli

    args = cli.build_parser().parse_args(
        [
            "intercept",
            "--upstream",
            "https://upstream.test/v1",
            "--workspace",
            str(tmp_path),
            "--record-decisions",
        ]
    )
    assert args.record_decisions is True


# -- I01/I02 hardening -------------------------------------------------------
def _optimizing_config(tmp_path: Path, **overrides: Any) -> InterceptorConfig:
    values: dict[str, Any] = {
        "upstream_url": "https://upstream.test/v1/chat/completions",
        "workspace": tmp_path,
        "optimize": True,
        "recovery_surface": "mcp",
        "record_path": tmp_path / "records.jsonl",
    }
    values.update(overrides)
    return InterceptorConfig(**values)


def test_optimize_requires_an_authorized_recovery_surface(tmp_path: Path) -> None:
    with pytest.raises(ValueError):
        _optimizing_config(tmp_path, recovery_surface=None)
    with pytest.raises(ValueError):
        _optimizing_config(tmp_path, recovery_surface="http")


def test_non_loopback_bind_is_rejected(tmp_path: Path) -> None:
    for host in ("0.0.0.0", "::", "192.168.1.10", "example.test"):
        with pytest.raises(ValueError):
            InterceptorConfig(upstream_url="https://upstream.test/v1/chat/completions", host=host)
    for host in ("127.0.0.1", "::1", "localhost"):
        assert (
            InterceptorConfig(
                upstream_url="https://upstream.test/v1/chat/completions", host=host
            ).host
            == host
        )


def test_recovery_boundary_probe_round_trips(tmp_path: Path) -> None:
    from terse.interceptor import verify_recovery_boundary

    service = TerseService(tmp_path)
    boundary = _run(verify_recovery_boundary(service, surface="mcp"))
    assert boundary.verified is True
    assert boundary.workspace_id == service.scope.workspace_id
    assert boundary.detail == "ok"


def test_recovery_boundary_probe_exercises_the_cli_surface(tmp_path: Path) -> None:
    from terse.interceptor import verify_recovery_boundary

    service = TerseService(tmp_path)
    boundary = _run(verify_recovery_boundary(service, surface="cli"))
    assert boundary.verified is True
    assert boundary.workspace_id == service.scope.workspace_id
    assert boundary.detail == "ok"


def test_recovery_boundary_unknown_surface_preserves_original(tmp_path: Path) -> None:
    from terse.interceptor import verify_recovery_boundary

    boundary = _run(verify_recovery_boundary(TerseService(tmp_path), surface="http"))
    assert boundary.verified is False
    assert boundary.detail == "unsupported_surface"


def test_mcp_recovery_is_workspace_bound(tmp_path: Path) -> None:
    from terse.interceptor import _mcp_recover

    workspace = tmp_path / "workspace"
    decoy = tmp_path / "decoy"
    workspace.mkdir()
    decoy.mkdir()
    service = TerseService(workspace)
    digest = service.store.put_blob(
        b"workspace-bound-probe",
        ref_id="probe",
        relpath="<probe>",
        expires_at=time.time() + 60.0,
    )
    ref = f"blob:{digest}"
    assert _run(_mcp_recover(workspace, ref))["status"] == "ok"  # type: ignore[index]
    assert _run(_mcp_recover(decoy, ref))["status"] != "ok"  # type: ignore[index]


def test_optimization_is_preserved_when_recovery_is_unavailable(tmp_path: Path) -> None:
    from terse.application import RecoverResult

    class NoRecoveryService(TerseService):
        def recover(self, ref: str, **kwargs: Any) -> RecoverResult:
            return RecoverResult(status="unavailable", ref_id=ref)

    captured: list[httpx2.Request] = []
    interceptor = RequestInterceptor(
        _optimizing_config(tmp_path),
        transport=httpx2.MockTransport(_capturing_handler(captured)),
        service=NoRecoveryService(tmp_path),
    )
    raw = json.dumps(_request_payload(_pytest_output())).encode()
    _run(_post(interceptor.app(), raw))
    assert captured[0].content == raw


def test_optimization_requires_post_transform_recovery_match(tmp_path: Path) -> None:
    from terse.application import RecoverResult

    class MismatchedRecoveryService(TerseService):
        def recover(self, ref: str, **kwargs: Any) -> RecoverResult:
            return RecoverResult(status="ok", ref_id=ref, data=b"different bytes")

    captured: list[httpx2.Request] = []
    interceptor = RequestInterceptor(
        _optimizing_config(tmp_path),
        transport=httpx2.MockTransport(_capturing_handler(captured)),
        service=MismatchedRecoveryService(tmp_path),
    )
    raw = json.dumps(_request_payload(_pytest_output())).encode()
    _run(_post(interceptor.app(), raw))
    assert captured[0].content == raw


# -- I04/I06/I07 hardening ---------------------------------------------------
def test_completed_stream_is_classified_complete(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{},"finish_reason":"stop"}]}\n\n'
            yield b"data: [DONE]\n\n"

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    _run(_post(app, payload, stream=True))
    assert _records(tmp_path / "records.jsonl")[0]["stream_outcome"] == "complete"


def test_incomplete_stream_is_never_classified_complete(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    from terse.interceptor import IncompleteStream

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    with pytest.raises(IncompleteStream):
        _run(_post(app, payload, stream=True))
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["stream_outcome"] == "incomplete"
    assert record["error"] == "incomplete_stream"
    partial = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
    assert record["response_bytes"] == len(partial)


def test_stream_disconnect_closes_upstream_and_is_not_complete(tmp_path: Path) -> None:
    closed = asyncio.Event()

    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            try:
                yield b'data: {"choices":[{"delta":{"content":"first"}}]}\n\n'
                yield b'data: {"choices":[{"delta":{"content":"second"}}]}\n\n'
            finally:
                closed.set()

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    sends = 0

    async def receive() -> FakeMessage:
        nonlocal body_sent
        if not body_sent:
            body_sent = True
            return {"type": "http.request", "body": payload, "more_body": False}
        return {"type": "http.disconnect"}

    async def send(message: FakeMessage) -> None:
        nonlocal sends
        if message["type"] == "http.response.body" and message.get("more_body"):
            sends += 1
            if sends >= 2:
                raise OSError("client gone")

    body_sent = False

    async def call() -> None:
        scope: FakeMessage = {
            "type": "http",
            "asgi": {"version": "3.0", "spec_version": "2.4"},
            "http_version": "1.1",
            "method": "POST",
            "scheme": "http",
            "path": "/v1/chat/completions",
            "raw_path": b"/v1/chat/completions",
            "query_string": b"",
            "root_path": "",
            "headers": [(b"host", b"interceptor.test"), (b"content-type", b"application/json")],
            "client": ("127.0.0.1", 1234),
            "server": ("127.0.0.1", 8765),
        }
        await app(scope, receive, send)

    from starlette.requests import ClientDisconnect

    with pytest.raises(ClientDisconnect):
        _run(call())
    assert closed.is_set()
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["stream_outcome"] == "client_disconnected"


def test_latency_separates_optimization_from_total(tmp_path: Path) -> None:
    import time as time_module

    class SlowService(TerseService):
        def filter_tool_output(self, payload: dict[str, Any]) -> dict[str, Any]:
            time_module.sleep(0.05)
            return super().filter_tool_output(payload)

    captured: list[httpx2.Request] = []
    interceptor = RequestInterceptor(
        _optimizing_config(tmp_path),
        transport=httpx2.MockTransport(_capturing_handler(captured)),
        service=SlowService(tmp_path),
    )
    _run(_post(interceptor.app(), json.dumps(_request_payload(_pytest_output())).encode()))
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["classification_ms"] is not None
    assert record["optimization_ms"] >= 40
    assert record["total_ms"] >= record["optimization_ms"]
    assert record["upstream_latency_ms"] is not None
    assert record["streaming_ms"] is None


def test_streaming_duration_is_measured(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            yield b'data: {"choices":[]}\n\n'
            await asyncio.sleep(0.03)
            yield b"data: [DONE]\n\n"

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app, _ = _app(tmp_path, handler)
    payload = json.dumps({"model": "m", "stream": True, "messages": []}).encode()
    _run(_post(app, payload, stream=True))
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["streaming_ms"] >= 20
    assert record["total_ms"] >= record["streaming_ms"]


def test_duplicate_response_headers_survive_through_httpx(tmp_path: Path) -> None:
    def handler(request: httpx2.Request) -> httpx2.Response:
        return httpx2.Response(
            200,
            headers=[
                ("content-type", "application/json"),
                ("x-multi", "a"),
                ("x-multi", "b"),
            ],
            content=b'{"ok": true}',
        )

    app, _ = _app(tmp_path, handler)

    async def call() -> httpx2.Response:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            return await client.post("/v1/chat/completions", content=b"{}")

    response = _run(call())
    assert response.headers.get_list("x-multi") == ["a", "b"]
    assert int(response.headers["content-length"]) == len(response.content)


def test_oversized_upstream_response_is_rejected(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        max_response_bytes=16,
        record_path=tmp_path / "records.jsonl",
    )
    app = RequestInterceptor(
        config, transport=httpx2.MockTransport(_capturing_handler(captured))
    ).app()
    status, _, body = _run(_post(app, b"{}"))
    assert status == 502
    assert json.loads(body)["error"]["code"] == "upstream_response_too_large"
    record = _records(tmp_path / "records.jsonl")[0]
    assert record["error"] == "response_too_large"


def test_streaming_client_uses_configured_idle_timeout(tmp_path: Path) -> None:
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        stream_idle_timeout_seconds=12.5,
    )
    interceptor = RequestInterceptor(config)
    client = interceptor._client(streaming=True)
    assert client.timeout.read == 12.5
    _run(client.aclose())


# -- measurement privacy / header multiplicity -------------------------------
def test_request_ids_are_safe_correlation_identifiers(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured))
    _run(_post(app, b"{}", headers={"x-request-id": "req-1"}))
    _run(_post(app, b"{}", headers={"x-request-id": "sk-live SECRET/value"}))
    records = _records(tmp_path / "records.jsonl")
    assert records[0]["request_id"] == "req-1"
    assert records[1]["request_id"].startswith("terse-")
    assert "SECRET" not in (tmp_path / "records.jsonl").read_text()


def test_duplicate_request_headers_are_forwarded(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured))

    async def call() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            await client.post(
                "/v1/chat/completions",
                content=b"{}",
                headers=[("content-type", "application/json"), ("x-tag", "a"), ("x-tag", "b")],
            )

    _run(call())
    assert captured[0].headers.get_list("x-tag") == ["a", "b"]


def test_sensitive_tool_output_is_never_transformed(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    sensitive = _pytest_output() + "\nAWS_KEY=AKIAABCDEFGHIJKLMNOP\n"
    raw = json.dumps(_request_payload(sensitive)).encode()
    _run(_post(app, raw))
    assert captured[0].content == raw


# -- fail-open and session-state hygiene -------------------------------------
def test_lone_surrogate_request_is_forwarded_untouched(tmp_path: Path) -> None:
    captured: list[httpx2.Request] = []
    app, _ = _app(tmp_path, _capturing_handler(captured), optimize=True)
    raw = b'{"model":"m","messages":[{"role":"user","content":"\\ud800"}]}'
    status, _, _ = _run(_post(app, raw))
    assert status == 200
    assert captured[0].content == raw


def test_session_state_is_pruned_to_live_slots() -> None:
    from terse.core.interception import SessionCompactionState
    from terse.interceptor import _prune_session_state

    state = SessionCompactionState(
        committed_slots=(("msg:1", "a" * 16, "stub-a"), ("msg:99", "b" * 16, "stub-b"))
    )
    pruned = _prune_session_state(state, {"msg:1"})
    assert [entry[0] for entry in pruned.committed_slots] == ["msg:1"]
    assert _prune_session_state(None, {"msg:1"}) is None


def test_remember_session_evicts_least_recently_used() -> None:
    from terse.core.interception import SessionCompactionState
    from terse.interceptor import MAX_TRACKED_SESSIONS

    interceptor = RequestInterceptor(
        InterceptorConfig(upstream_url="https://upstream.test/v1/chat/completions")
    )
    for i in range(MAX_TRACKED_SESSIONS):
        interceptor._remember_session(f"s{i}", SessionCompactionState())
    interceptor._remember_session("s0", SessionCompactionState())  # refresh s0
    interceptor._remember_session("new", SessionCompactionState())
    assert "s0" in interceptor._sessions
    assert "s1" not in interceptor._sessions


def test_recovery_probe_does_not_hold_the_optimize_lock(tmp_path: Path, monkeypatch) -> None:
    import terse.interceptor as interceptor_mod
    from terse.interceptor import RecoveryBoundary

    interceptor = RequestInterceptor(
        InterceptorConfig(
            upstream_url="https://upstream.test/v1/chat/completions", workspace=tmp_path
        )
    )
    release = asyncio.Event()

    async def fake_probe(service, *, surface):
        await release.wait()
        return RecoveryBoundary(surface=surface, workspace_id="w", verified=True, detail="ok")

    monkeypatch.setattr(interceptor_mod, "verify_recovery_boundary", fake_probe)

    async def scenario() -> tuple[bool, bool]:
        probe = asyncio.create_task(interceptor._recovery_ready())
        await asyncio.sleep(0)  # let the probe start and take its lock
        optimize_lock_free = not interceptor._optimize_lock.locked()
        release.set()
        return await probe, optimize_lock_free

    ready, optimize_lock_free = _run(scenario())
    assert ready is True
    assert optimize_lock_free is True
