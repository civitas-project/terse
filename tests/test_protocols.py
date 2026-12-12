"""Tests for Canonical Conversation IR and multi-protocol interceptor codecs."""

from __future__ import annotations

import asyncio
import json
from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any

import httpx2
import pytest

from terse.application import TerseService
from terse.core.measurement import (
    UsageDiagnosis,
    anthropic_provider_usage,
    responses_provider_usage,
    usage_from_protocol_body,
)
from terse.core.optimization import MARKER
from terse.core.protocols import (
    apply_patches,
    decode_request,
    infer_protocol_from_url,
    verify_protocol_request,
)
from terse.interceptor import IncompleteStream, InterceptorConfig, RequestInterceptor


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def _pytest_output() -> str:
    pad = "\n".join(f"test_suite.py::test_pad_{i:02d} PASSED" for i in range(70))
    return (
        "============================= test session starts ==============================\n"
        f"{pad}\n"
        "test_suite.py::test_zebra_quota_marker PASSED\n"
        "FAILED test_suite.py::test_fail - assert 1 == 2\n"
        "========================= 1 failed, 71 passed in 0.12s =========================\n"
    )


def test_infer_protocol_from_url() -> None:
    assert (
        infer_protocol_from_url("https://api.openai.com/v1/chat/completions") == "chat_completions"
    )
    assert infer_protocol_from_url("https://api.openai.com/v1/responses") == "responses"
    assert infer_protocol_from_url("https://api.anthropic.com/v1/messages") == "anthropic_messages"


def test_canonical_ir_lossless_patch_and_integrity_for_all_protocols() -> None:
    # 1. OpenAI Responses API
    resp_payload: dict[str, object] = {
        "model": "gpt-5",
        "instructions": "Be precise.",
        "reasoning": {"effort": "medium"},
        "input": [
            {"type": "message", "role": "user", "content": "check 'zebra_quota'"},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "bash",
                "arguments": '{"command": "pytest -v"}',
            },
            {"type": "function_call_output", "call_id": "call_1", "output": "raw output"},
        ],
    }
    conv_r = decode_request("responses", resp_payload)
    assert conv_r.protocol == "responses"
    assert len(conv_r.tool_results) == 1
    assert conv_r.tool_results[0].slot_id == "input:2"
    assert conv_r.tool_results[0].origin is not None
    assert conv_r.tool_results[0].origin.tool_class == "shell"

    patched_r = apply_patches(
        "responses", resp_payload, {"input:2": f"{MARKER} tool=bash status=success\n"}
    )
    assert verify_protocol_request("responses", resp_payload, patched_r, frozenset({"input:2"})).ok
    assert patched_r["reasoning"] == {"effort": "medium"}
    assert patched_r["instructions"] == "Be precise."

    # 2. Anthropic Messages API (list-of-text-block tool_result + unknown fields)
    anth_payload: dict[str, object] = {
        "model": "claude-sonnet",
        "system": [{"type": "text", "text": "Stay safe.", "cache_control": {"type": "ephemeral"}}],
        "messages": [
            {"role": "user", "content": "read foo.py"},
            {
                "role": "assistant",
                "content": [
                    {"type": "thinking", "thinking": "hmm", "signature": "sig123"},
                    {
                        "type": "tool_use",
                        "id": "tu_1",
                        "name": "read_file",
                        "input": {"file_path": "foo.py"},
                    },
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "tu_1",
                        "cache_control": {"type": "ephemeral"},
                        "content": [{"type": "text", "text": "long file content"}],
                    }
                ],
            },
        ],
    }
    conv_a = decode_request("anthropic_messages", anth_payload)
    assert conv_a.protocol == "anthropic_messages"
    assert len(conv_a.tool_results) == 1
    assert conv_a.tool_results[0].slot_id == "msg:2:blk:0"
    assert conv_a.tool_results[0].origin is not None
    assert conv_a.tool_results[0].origin.file_path == "foo.py"

    patched_a = apply_patches(
        "anthropic_messages", anth_payload, {"msg:2:blk:0": f"{MARKER} tool=read\n"}
    )
    assert verify_protocol_request(
        "anthropic_messages", anth_payload, patched_a, frozenset({"msg:2:blk:0"})
    ).ok
    # Protected thinking signature & cache_control preserved identically
    assert patched_a["messages"][1]["content"][0]["signature"] == "sig123"
    assert patched_a["messages"][2]["content"][0]["cache_control"] == {"type": "ephemeral"}

    # Tampering with an unpatched message fails verification
    bad_a = apply_patches("anthropic_messages", anth_payload, {"msg:2:blk:0": f"{MARKER} x\n"})
    bad_a["system"][0]["text"] = "tampered"
    assert not verify_protocol_request(
        "anthropic_messages", anth_payload, bad_a, frozenset({"msg:2:blk:0"})
    ).ok


def test_responses_and_anthropic_provider_usage_normalization() -> None:
    ru = responses_provider_usage(
        {
            "input_tokens": 100,
            "output_tokens": 25,
            "total_tokens": 125,
            "input_tokens_details": {"cached_tokens": 40},
            "output_tokens_details": {"reasoning_tokens": 5},
        },
        provider="api.openai.com",
        request_id="req-1",
        attempt_id="1",
        semantics="openai_responses",
    )
    assert ru is not None
    assert ru.diagnosis is UsageDiagnosis.CONSISTENT
    assert ru.single_count_total() == 125

    ru_unknown = responses_provider_usage(
        {"input_tokens": 100, "output_tokens": 25, "total_tokens": 125},
        provider="gateway",
        request_id="req-2",
        attempt_id="1",
    )
    assert ru_unknown is not None
    assert ru_unknown.diagnosis is UsageDiagnosis.UNVERIFIED
    assert ru_unknown.single_count_total() == 125

    au = anthropic_provider_usage(
        {
            "input_tokens": 50,
            "output_tokens": 20,
            "cache_read_input_tokens": 100,
            "cache_creation_input_tokens": 10,
        },
        provider="api.anthropic.com",
        request_id="req-3",
        attempt_id="1",
        semantics="anthropic_messages",
    )
    assert au is not None
    assert au.diagnosis is UsageDiagnosis.CONSISTENT
    assert au.single_count_total() == 170  # input + output + disjoint cache_read

    au_bad = anthropic_provider_usage(
        {"input_tokens": -1, "output_tokens": 10},
        provider="api.anthropic.com",
        request_id="req-4",
        attempt_id="1",
    )
    assert au_bad is not None
    assert au_bad.diagnosis is UsageDiagnosis.MALFORMED
    assert au_bad.single_count_total() is None

    assert usage_from_protocol_body(
        "responses", json.dumps({"response": {"usage": {"input_tokens": 5}}}).encode()
    ) == {"input_tokens": 5}


def test_interceptor_responses_protocol_relay_optimize_and_route_isolation(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "resp_1",
                "output": [],
                "usage": {
                    "input_tokens": 200,
                    "output_tokens": 20,
                    "total_tokens": 220,
                    "input_tokens_details": {"cached_tokens": 50},
                },
            },
        )

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/responses",
        workspace=tmp_path,
        optimize=True,
        recovery_surface="cli",
        record_path=tmp_path / "records.jsonl",
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()

    payload = {
        "model": "gpt-5",
        "instructions": "Keep exact failure.",
        "input": [
            {"type": "message", "role": "user", "content": "Find 'zebra_quota'."},
            {
                "type": "function_call",
                "call_id": "call_1",
                "name": "bash",
                "arguments": '{"command": "pytest -v test_suite.py"}',
            },
            {
                "type": "function_call_output",
                "call_id": "call_1",
                "output": f"<exit_code>1</exit_code>\n{_pytest_output()}",
            },
        ],
    }

    async def call() -> tuple[int, int]:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            r1 = await client.post("/v1/responses", json=payload)
            # F-I01 route isolation: chat_completions path must 404 on a responses interceptor
            r2 = await client.post("/v1/chat/completions", json={"messages": []})
            return r1.status_code, r2.status_code

    s1, s2 = _run(call())
    assert s1 == 200
    assert s2 == 404
    sent_output = captured[0]["input"][2]["output"]
    assert sent_output.startswith(MARKER)
    assert "test_zebra_quota_marker" in sent_output

    digest = sent_output.split("ref=blob:")[1].split(";")[0]
    rec = TerseService(tmp_path).recover(f"blob:{digest}")
    assert rec.status == "ok"
    assert rec.data == f"<exit_code>1</exit_code>\n{_pytest_output()}".encode()

    record = json.loads((tmp_path / "records.jsonl").read_text().splitlines()[0])
    assert record["protocol"] == "responses"
    assert record["provider_usage"]["total_tokens"] == 220
    assert record["provider_usage"]["cached_input_tokens"] == 50


def test_interceptor_anthropic_messages_streaming_and_incomplete_abort(tmp_path: Path) -> None:
    def stream_complete(_req: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            msg_start = json.dumps(
                {
                    "type": "message_start",
                    "message": {"usage": {"input_tokens": 80, "cache_read_input_tokens": 120}},
                }
            ).encode()
            msg_delta = json.dumps(
                {"type": "message_delta", "usage": {"output_tokens": 15}}
            ).encode()
            yield b"event: message_start\ndata: " + msg_start + b"\n\n"
            yield b"event: message_delta\ndata: " + msg_delta + b"\n\n"
            yield b'event: message_stop\ndata: {"type":"message_stop"}\n\n'

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/messages",
        record_path=tmp_path / "records.jsonl",
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(stream_complete)).app()

    async def call_stream() -> int:
        transport = httpx2.ASGITransport(app=app)
        async with (
            httpx2.AsyncClient(transport=transport, base_url="http://interceptor.test") as client,
            client.stream(
                "POST", "/v1/messages", json={"model": "claude", "stream": True, "messages": []}
            ) as resp,
        ):
            _ = b"".join([c async for c in resp.aiter_bytes()])
            return resp.status_code

    assert _run(call_stream()) == 200
    record = json.loads((tmp_path / "records.jsonl").read_text().splitlines()[0])
    assert record["protocol"] == "anthropic_messages"
    assert record["stream_outcome"] == "complete"
    assert record["provider_usage"]["input_tokens"] == 80
    assert record["provider_usage"]["cached_input_tokens"] == 120
    assert record["provider_usage"]["output_tokens"] == 15

    # Incomplete SSE (no message_stop) must NOT be classified complete
    def stream_incomplete(_req: httpx2.Request) -> httpx2.Response:
        async def body() -> AsyncIterator[bytes]:
            msg_start = json.dumps(
                {"type": "message_start", "message": {"usage": {"input_tokens": 10}}}
            ).encode()
            yield b"event: message_start\ndata: " + msg_start + b"\n\n"

        return httpx2.Response(200, headers={"content-type": "text/event-stream"}, content=body())

    app_bad = RequestInterceptor(
        InterceptorConfig(
            upstream_url="https://upstream.test/v1/messages",
            record_path=tmp_path / "records_bad.jsonl",
        ),
        transport=httpx2.MockTransport(stream_incomplete),
    ).app()

    async def call_incomplete() -> None:
        transport = httpx2.ASGITransport(app=app_bad)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            with pytest.raises((httpx2.HTTPError, IncompleteStream)):
                async with client.stream(
                    "POST", "/v1/messages", json={"model": "claude", "stream": True, "messages": []}
                ) as resp:
                    _ = [c async for c in resp.aiter_bytes()]

    _run(call_incomplete())
    bad_rec = json.loads((tmp_path / "records_bad.jsonl").read_text().splitlines()[0])
    assert bad_rec["stream_outcome"] == "incomplete"
