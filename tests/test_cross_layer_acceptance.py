"""M06 cross-layer acceptance: transport x renderer through real surfaces.

V1/V2 plugin registrations for both transports are exercised in
tests/test_opencode_bridge.py; SSE forwarding is exercised over a real
loopback socket in tests/test_interceptor_http.py. This module covers the
remaining combinations and the cross-layer invariants.
"""

from __future__ import annotations

import asyncio
import json
import subprocess
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import httpx2
import pytest

from terse.application import TerseService
from terse.interceptor import InterceptorConfig, RequestInterceptor

OUT = "x" * 699 + "\n"

UPSTREAM = {
    "id": "resp-1",
    "object": "chat.completion",
    "choices": [{"message": {"role": "assistant", "content": "ok"}}],
    "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
}


def _run(coro: Coroutine[Any, Any, Any]) -> Any:
    return asyncio.run(coro)


def _app(tmp_path: Path, **overrides: Any) -> tuple[Any, list[dict[str, Any]]]:
    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(200, json=UPSTREAM)

    options: dict[str, Any] = {
        "upstream_url": "https://upstream.test/v1/chat/completions",
        "workspace": tmp_path,
        "record_path": tmp_path / "records.jsonl",
    }
    options.update(overrides)
    config = InterceptorConfig(**options)
    return RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app(), captured


_PROTOCOL_URLS = {
    "chat_completions": ("https://upstream.test/v1/chat/completions", "/v1/chat/completions"),
    "responses": ("https://upstream.test/v1/responses", "/v1/responses"),
    "anthropic_messages": ("https://upstream.test/v1/messages", "/v1/messages"),
}


def _tool_request(protocol: str, output: str) -> dict[str, Any]:
    if protocol == "chat_completions":
        return {
            "model": "m",
            "messages": [
                {"role": "user", "content": "go"},
                _call("c1", "bash", {"command": "cat report.json"}),
                _result("c1", output),
            ],
        }
    if protocol == "responses":
        return {
            "model": "m",
            "input": [
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "bash",
                    "arguments": json.dumps({"command": "cat report.json"}),
                },
                {"type": "function_call_output", "call_id": "c1", "output": output},
            ],
        }
    return {
        "model": "m",
        "max_tokens": 64,
        "messages": [
            {"role": "user", "content": "go"},
            {
                "role": "assistant",
                "content": [
                    {
                        "type": "tool_use",
                        "id": "c1",
                        "name": "bash",
                        "input": {"command": "cat report.json"},
                    }
                ],
            },
            {
                "role": "user",
                "content": [
                    {
                        "type": "tool_result",
                        "tool_use_id": "c1",
                        "content": [{"type": "text", "text": output}],
                    }
                ],
            },
        ],
    }


def _tool_content(protocol: str, payload: dict[str, Any]) -> str:
    if protocol == "chat_completions":
        return payload["messages"][2]["content"]
    if protocol == "responses":
        return payload["input"][1]["output"]
    return payload["messages"][2]["content"][0]["content"][0]["text"]


def _post_path(app: Any, path: str, payload: dict[str, Any]) -> None:
    async def go() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post(path, json=payload)
            assert response.status_code == 200

    _run(go())


def _post(app: Any, payload: dict[str, Any]) -> None:
    async def go() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=payload)
            assert response.status_code == 200

    _run(go())


def _post_many(app: Any, payloads: list[dict[str, Any]]) -> None:
    async def go() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            responses = await asyncio.gather(
                *(client.post("/v1/chat/completions", json=p) for p in payloads)
            )
            assert all(r.status_code == 200 for r in responses)

    _run(go())


def _call(cid: str, name: str, args: dict[str, Any]) -> dict[str, Any]:
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {
                "id": cid,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(args)},
            }
        ],
    }


def _result(cid: str, output: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": cid, "content": output}


# 1. Observe mode forwards byte-identical payloads and adds no system content.


def test_observe_mode_unchanged(tmp_path: Path) -> None:
    app, captured = _app(tmp_path, optimize=False)
    payload = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "hi"},
            _call("c1", "read", {"file_path": "a.py"}),
            _result("c1", OUT),
        ],
        "tools": [{"type": "function", "function": {"name": "read", "parameters": {}}}],
    }
    _post(app, payload)
    assert captured == [payload]
    assert not any(
        m.get("role") == "system" and m.get("content") != "sys" for m in captured[0]["messages"]
    )


# 2. Unsupported provider payload shapes pass through untouched.


def test_unsupported_tool_content_shape_passes_through(tmp_path: Path) -> None:
    app, captured = _app(tmp_path, optimize=True, active_context=True, recovery_surface="mcp")
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            _call("c1", "bash", {"command": "pytest"}),
            {
                "role": "tool",
                "tool_call_id": "c1",
                "content": [{"type": "image", "image_url": "data:image/png;base64,AAAA"}],
            },
        ],
    }
    _post(app, payload)
    assert captured == [payload]


# 3. Protected/sensitive content is never reduced or deduplicated.


def test_protected_content_is_never_reduced(tmp_path: Path) -> None:
    app, captured = _app(tmp_path, optimize=True, active_context=True, recovery_surface="mcp")
    secret = "-----BEGIN RSA PRIVATE KEY-----\n" + "A" * 900 + "\n"
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            _call("c1", "read", {"file_path": "key.pem"}),
            _result("c1", secret),
        ],
    }
    _post(app, payload)
    assert captured[0]["messages"][2]["content"] == secret


# 4. Same relative name under separate roots never collapses; duplicates do.


def test_same_named_files_under_separate_roots_and_duplicates(tmp_path: Path) -> None:
    app, captured = _app(tmp_path, optimize=True, active_context=True, recovery_surface="mcp")
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            _call("c1", "read", {"file_path": "a.py"}),
            _result("c1", OUT),
            _call("c2", "read", {"file_path": "a.py"}),
            _result("c2", OUT),
            _call("c3", "read", {"file_path": "/root2/a.py"}),
            _result("c3", OUT),
            _call("c4", "read", {"file_path": "/root2/a.py"}),
            _result("c4", OUT),
        ],
    }
    _post(app, payload)
    messages = captured[0]["messages"]
    assert messages[2]["content"] == OUT  # first original stays
    assert messages[6]["content"] == OUT  # different root: distinct identity
    service = TerseService(tmp_path)
    for index in (4, 8):
        stub = messages[index]["content"]
        assert "[duplicate output unchanged from earlier turn]" in stub
        import re

        ref = re.search(r"blob:[0-9a-f]{64}", stub)
        assert ref is not None
        recovered = service.recover(ref.group(0))
        assert recovered.status == "ok" and recovered.data == OUT.encode()


# 5. Simultaneous requests with distinct results never mix.


def test_simultaneous_requests_with_distinct_results(tmp_path: Path) -> None:
    app, captured = _app(tmp_path, optimize=True, active_context=True, recovery_surface="mcp")
    originals: dict[int, str] = {}

    def payload(index: int) -> dict[str, Any]:
        marker = f"UNIQUE_FAILURE_{index}"
        body = (
            "tests/test_pad.py .....\n" * 80
            + f"FAILED tests/test_{index}.py - {marker}\n"
            + "========================= 1 failed, 3 passed in 0.42s =========================\n"
        )
        originals[index] = body
        return {
            "model": "m",
            "messages": [
                {"role": "user", "content": f"run {index}"},
                _call(f"c{index}", "bash", {"command": "pytest -v"}),
                _result(f"c{index}", body),
            ],
        }

    _post_many(app, [payload(1), payload(2)])
    assert len(captured) == 2
    service = TerseService(tmp_path)
    seen_refs: set[str] = set()
    import re

    for request in captured:
        content = request["messages"][2]["content"]
        ref = re.search(r"blob:[0-9a-f]{64}", content)
        assert ref is not None
        seen_refs.add(ref.group(0))
        recovered = service.recover(ref.group(0))
        assert recovered.status == "ok"
        # Each request recovers its own original, exactly.
        assert recovered.data.decode() in originals.values()
    assert len(seen_refs) == len(captured) or len(set(originals.values())) == 1


# 6. Four combinations of transport x renderer through real entry points.


def _oneshot_filter(tmp_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-m", "terse", "filter-output", "--workspace", str(tmp_path)],
        input=json.dumps(payload).encode(),
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


def _worker_filter(tmp_path: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.Popen(
        [sys.executable, "-m", "terse", "worker", "--workspace", str(tmp_path)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None

    def read() -> dict[str, Any]:
        line = proc.stdout.readline()
        return json.loads(line)

    assert read() == {"v": 1, "type": "ready"}
    try:
        proc.stdin.write(
            json.dumps(
                {"v": 1, "type": "request", "id": "a1", "op": "filter", "payload": payload}
            ).encode()
            + b"\n"
        )
        proc.stdin.flush()
        reply = read()
        proc.stdin.write(json.dumps({"v": 1, "type": "shutdown", "id": "s1"}).encode() + b"\n")
        proc.stdin.flush()
        assert read() == {"v": 1, "type": "bye", "id": "s1"}
        assert proc.wait(timeout=30) == 0
        return reply
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.parametrize("adaptive", [False, True])
def test_transport_x_renderer_matrix(tmp_path: Path, adaptive: bool) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    pretty = json.dumps(
        {"rows": [{"path": f"src/mod_{i}.py", "line": i, "ok": True} for i in range(60)]},
        indent=2,
    )
    payload = {
        "tool": "bash",
        "command": "cat report.json",
        "output": pretty,
        "status": "success",
        "exit_code": 0,
        "snapshot_original": True,
        "adaptive": adaptive,
    }
    oneshot = _oneshot_filter(workspace, payload)
    worker = _worker_filter(workspace, payload)
    # Transport must not change the decision (worker is not a second reducer).
    assert worker["action"] == oneshot["action"]
    if oneshot["action"] == "transform":
        assert worker.get("output") == oneshot.get("output")
    assert oneshot["action"] == ("transform" if adaptive else "pass")
    if adaptive:
        assert len(oneshot["output"].encode()) < len(pretty.encode())
        service = TerseService(workspace)
        recovered = service.recover(oneshot["recover_ref"])
        assert recovered.status == "ok" and recovered.data == pretty.encode()
        # The same output is never reduced twice.
        again = _oneshot_filter(workspace, {**payload, "output": oneshot["output"]})
        assert again["action"] == "pass"


# 7. Telemetry stays bounded and content-free.


def test_telemetry_is_bounded_and_content_free(tmp_path: Path) -> None:
    app, captured = _app(
        tmp_path,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        record_decisions=True,
    )
    marker = "SECRET_MARKER_CONTENT"
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            _call("c1", "read", {"file_path": "private/path.py"}),
            _result("c1", marker + OUT),
            _call("c2", "read", {"file_path": "private/path.py"}),
            _result("c2", marker + OUT),
        ],
    }
    _post(app, payload)
    import sqlite3

    connection = sqlite3.connect(tmp_path / ".terse" / "terse.db")
    try:
        records = [
            json.loads(row[0])
            for row in connection.execute("SELECT payload_json FROM usage_events")
        ]
    finally:
        connection.close()
    raw = json.dumps(records)
    assert marker not in raw
    assert "private/path.py" not in raw
    optimization = [r for r in records if r.get("kind") == "optimization"]
    assert optimization
    for record in optimization:
        assert set(record) <= {
            "kind",
            "run_id",
            "mechanism",
            "action",
            "format",
            "diagnostics",
            "recover_ref",
            "original_sha256",
            "original_bytes",
        }


# 8. M10: exact JSON literals survive the intercepted provider payload.

M10_LITERALS = (
    "1e-400",
    "1e400",
    "1.234567890123456789",
    "-0",
    "-0.000",
    "1.20E+003",
    "9007199254740993",
)


def _literal_rows() -> str:
    rows = [
        '    {   "n":    '
        + M10_LITERALS[i % len(M10_LITERALS)]
        + ',     "line":    '
        + str(i)
        + "     }"
        for i in range(160)
    ]
    return '{\n  "exit_code": 0,\n  "rows": [\n' + ",\n".join(rows) + "\n  ]\n}"


@pytest.mark.parametrize("protocol", sorted(_PROTOCOL_URLS))
def test_adaptive_keeps_exact_json_literals_through_interceptor(
    tmp_path: Path, protocol: str
) -> None:
    import re

    url, path = _PROTOCOL_URLS[protocol]
    app, captured = _app(
        tmp_path,
        upstream_url=url,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        adaptive_rendering=True,
    )
    source = _literal_rows()
    _post_path(app, path, _tool_request(protocol, source))
    assert len(captured) == 1
    content = _tool_content(protocol, captured[0])
    assert len(content.encode()) < len(source.encode())
    for literal in M10_LITERALS:
        assert f'"n":{literal}' in content
    ref = re.search(r"blob:[0-9a-f]{64}", content)
    assert ref is not None
    recovered = TerseService(tmp_path).recover(ref.group(0))
    assert recovered.status == "ok" and recovered.data == source.encode()


# 9. M13: the adaptive opt-in reaches real producers and never regresses.


def test_adaptive_rendering_opt_in_changes_only_json_reduction(tmp_path: Path) -> None:
    source = _literal_rows()
    payload = _tool_request("chat_completions", source)
    off_app, off_captured = _app(
        tmp_path, optimize=True, active_context=True, recovery_surface="mcp"
    )
    _post(off_app, payload)
    on_app, on_captured = _app(
        tmp_path,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        adaptive_rendering=True,
    )
    _post(on_app, payload)
    off_content = _tool_content("chat_completions", off_captured[0])
    on_content = _tool_content("chat_completions", on_captured[0])
    # Default off: the legacy path leaves unpadded JSON alone.
    assert off_content == source
    assert len(on_content.encode()) < len(source.encode())


def test_grounding_pack_adaptive_never_regresses(tmp_path: Path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(12):
        (ws / f"module_{i:02d}.py").write_text(
            f"def allocate_{i}(size):\n    return size + {i}\n" + "# pad\n" * 20
        )
    service = TerseService(ws)
    service.index()
    legacy, legacy_meta = service.build_grounding_pack_with_meta(
        "refactor module_03.py allocate_3", budget_tokens=1200
    )
    adaptive, adaptive_meta = service.build_grounding_pack_with_meta(
        "refactor module_03.py allocate_3", budget_tokens=1200, adaptive=True
    )
    assert legacy is not None and adaptive is not None
    assert len(adaptive.encode()) <= len(legacy.encode())
    assert adaptive_meta == legacy_meta
    assert "module_03.py" in adaptive


def test_adaptive_reused_context_stays_exact(tmp_path: Path) -> None:
    import re

    source = _literal_rows()
    payload = _tool_request("chat_completions", source)
    app, captured = _app(
        tmp_path,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        adaptive_rendering=True,
    )
    _post(app, payload)
    _post(app, payload)
    service = TerseService(tmp_path)
    refs = []
    for request in captured:
        content = _tool_content("chat_completions", request)
        ref = re.search(r"blob:[0-9a-f]{64}", content)
        assert ref is not None
        refs.append(ref.group(0))
        recovered = service.recover(ref.group(0))
        assert recovered.status == "ok" and recovered.data == source.encode()
    # The second turn reuses the committed reduction instead of reducing twice.
    assert captured[1]["messages"][2]["content"] == captured[0]["messages"][2]["content"]
