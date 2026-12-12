"""Unit and integration tests for Terse Context Compiler V7 (Tier 2 optimizations)."""

from __future__ import annotations

import asyncio
import json
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import httpx2

from terse.core.protocols import (
    apply_active_patches,
    apply_anthropic_cache_control,
    prune_unused_tools,
    trim_system_for_pruned_tools,
    verify_active_request,
)
from terse.interceptor import InterceptorConfig, RequestInterceptor


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


_REALISTIC_OPENCODE_SYSTEM = (
    "You are an AI agent running in OpenCode, a coding agent harness. Help the user "
    "accomplish their goals using the tools you have available.\n\n"
    "# Harness\n"
    "- Prefer dedicated tools over shell commands; fall back to the shell when a tool "
    "cannot do what you need.\n"
    "- Use the edit tool for targeted changes to existing text files.\n\n"
    "# Communication\n"
    "- Use clear file paths when referring to files.\n\n"
    "# Working in codebases\n"
    "- Keep changes consistent with surrounding code.\n\n"
    "# Your Model\n"
    "- Name: m\n"
    "# Code Mode\n\n"
    "The tools listed below, and `search`, cannot be called directly: they only work "
    "as JavaScript inside the `execute` tool.\n\n"
    "## Code Mode tools (call only inside `execute`)\n\n"
    "- automation (5 tools, none shown)\n"
    "- generate_image (1 tool, none shown)\n"
    "- opencode (10 tools, 4 shown)\n"
    "  - tools.opencode.worktree_create({ name: string })\n\n"
    "Skills provide specialized instructions and workflows for specific tasks.\n"
    "Use the skill tool to load a skill when a task matches its description.\n"
    "<available_skills>\n"
    "  <skill>\n"
    "    <id>opencode</id>\n"
    "    <name>OpenCode</name>\n"
    "    <description>OpenCode help skill.</description>\n"
    "  </skill>\n"
    "</available_skills>\n\n"
    "Today's date: Sat Dec 12 2026\n\n"
    "<env>\n"
    "  Workspace root folder: /tmp/ws\n"
    "  Platform: linux\n"
    "</env>\n"
    "When you create a worktree outside the current working directory and intend to "
    "use it as your primary working directory, consider using `execute` to call "
    "`tools.opencode.session.move` and make the worktree the session's working directory."
)


# -- 1. Safe Code-Mode execute pruning vs generic shell execute --------------


def test_code_mode_execute_pruning_protects_generic_shell_execute() -> None:
    opencode_payload: dict[str, Any] = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "shell",
                    "description": "Execute a shell command.",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "execute",
                    "description": (
                        "Run JavaScript in a confined Code Mode runtime against catalog tools."
                    ),
                    "parameters": {"type": "object", "properties": {"code": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "skill",
                    "description": "Load a specialized skill.",
                    "parameters": {"type": "object", "properties": {"name": {"type": "string"}}},
                },
            },
        ],
        "messages": [
            {"role": "system", "content": _REALISTIC_OPENCODE_SYSTEM},
            {"role": "user", "content": "Fix calc.py and run pytest."},
        ],
    }
    pruned, pruned_cnt, kept = prune_unused_tools(
        "chat_completions", opencode_payload, user_text="Fix calc.py and run pytest."
    )
    assert pruned is not None and pruned_cnt == 2
    assert kept == frozenset({"shell"})

    # Contract check allows Code-Mode `execute` pruning only when `shell` co-exists
    patched = apply_active_patches(
        "chat_completions", opencode_payload, tool_patches={}, compacted_tools=pruned
    )
    ok_res = verify_active_request(
        "chat_completions",
        opencode_payload,
        patched,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
        allow_tool_pruning=True,
    )
    assert ok_res.ok, ok_res.reason

    # Generic harness with standalone `execute` as its shell tool MUST NOT prune `execute`
    generic_payload: dict[str, Any] = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "execute",
                    "description": "Run a shell command in the workspace.",
                    "parameters": {"type": "object", "properties": {"command": {"type": "string"}}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "question",
                    "description": "Ask user clarifying questions.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ],
        "messages": [{"role": "user", "content": "Fix calc.py"}],
    }
    pruned_g, cnt_g, kept_g = prune_unused_tools(
        "chat_completions", generic_payload, user_text="Fix calc.py"
    )
    assert pruned_g is not None and cnt_g == 1
    assert kept_g == frozenset({"execute"})

    # Reject dropping generic `execute` in verify_active_request
    tampered = apply_active_patches(
        "chat_completions",
        generic_payload,
        tool_patches={},
        compacted_tools=[generic_payload["tools"][1]],
    )
    bad = verify_active_request(
        "chat_completions",
        generic_payload,
        tampered,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
        allow_tool_pruning=True,
    )
    assert not bad.ok and "protected_tool_pruned:execute" in bad.reason


# -- 2. Opt-in system sync for pruned tools (zero injection, default off) ----


def test_trim_system_for_pruned_tools_removes_dead_code_mode_and_skills_only() -> None:
    payload: dict[str, Any] = {
        "model": "m",
        "messages": [
            {"role": "system", "content": _REALISTIC_OPENCODE_SYSTEM},
            {"role": "user", "content": "Fix calc.py"},
        ],
    }
    sys_trim, saved = trim_system_for_pruned_tools(
        "chat_completions",
        payload,
        pruned_tool_names=frozenset({"execute", "skill"}),
    )
    assert isinstance(sys_trim, dict) and saved > 700
    trimmed_text = sys_trim[0]
    assert "# Harness" in trimmed_text
    assert "# Communication" in trimmed_text
    assert "# Working in codebases" in trimmed_text
    assert "# Your Model" in trimmed_text
    assert "<env>" in trimmed_text
    assert "Today's date:" in trimmed_text
    assert "# Code Mode" not in trimmed_text
    assert "<available_skills>" not in trimmed_text
    assert "tools.opencode.session.move" not in trimmed_text

    patched = apply_active_patches(
        "chat_completions", payload, tool_patches={}, system_trim=sys_trim
    )
    # Default verify_active_request (allow_system_trim=False) FORBIDS touching system (A08)
    denied = verify_active_request(
        "chat_completions", payload, patched, patched_tool_slots=frozenset()
    )
    assert not denied.ok and "unauthorized_message_changed" in denied.reason

    # Opt-in allow_system_trim=True passes strictly
    allowed = verify_active_request(
        "chat_completions",
        payload,
        patched,
        patched_tool_slots=frozenset(),
        allow_system_trim=True,
    )
    assert allowed.ok, allowed.reason

    # Any injected line inside system is strictly rejected even when allow_system_trim=True
    injected = apply_active_patches(
        "chat_completions",
        payload,
        tool_patches={},
        system_trim={0: "# Harness\nINJECTED UNTRUSTED LINE"},
    )
    rejected = verify_active_request(
        "chat_completions",
        payload,
        injected,
        patched_tool_slots=frozenset(),
        allow_system_trim=True,
    )
    assert not rejected.ok and "unauthorized_system_trim" in rejected.reason


# -- 3. Anthropic cache_control breakpoint injection -------------------------


def test_anthropic_cache_control_breakpoints_and_contract_verification() -> None:
    payload: dict[str, Any] = {
        "model": "claude-sonnet",
        "max_tokens": 1024,
        "system": _REALISTIC_OPENCODE_SYSTEM,
        "tools": [
            {
                "name": "read",
                "description": "Read file",
                "input_schema": {"type": "object", "properties": {"path": {"type": "string"}}},
            },
            {
                "name": "execute",
                "description": "Run JavaScript in Code Mode.",
                "input_schema": {"type": "object", "properties": {"code": {"type": "string"}}},
            },
            {
                "name": "bash",
                "description": "Run shell command",
                "input_schema": {"type": "object", "properties": {"command": {"type": "string"}}},
            },
        ],
        "messages": [
            {"role": "user", "content": "Inspect calc.py"},
            {
                "role": "assistant",
                "content": [{"type": "tool_use", "id": "tu_1", "name": "bash", "input": {}}],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "tu_1", "content": "ok"}],
            },
        ],
    }
    sys_trim, _ = trim_system_for_pruned_tools(
        "anthropic_messages", payload, pruned_tool_names=frozenset({"execute"})
    )
    assert isinstance(sys_trim, str)
    pruned_tools, _cnt, _kept = prune_unused_tools(
        "anthropic_messages", payload, user_text="Inspect calc.py"
    )
    patched = apply_active_patches(
        "anthropic_messages",
        payload,
        tool_patches={},
        compacted_tools=pruned_tools,
        system_trim=sys_trim,
    )
    cached, added = apply_anthropic_cache_control(patched)
    assert cached is not None and added == 3
    assert cached["tools"][-1]["cache_control"] == {"type": "ephemeral"}
    assert cached["system"][0]["cache_control"] == {"type": "ephemeral"}
    assert cached["messages"][-2]["content"][-1]["cache_control"] == {"type": "ephemeral"}

    check = verify_active_request(
        "anthropic_messages",
        payload,
        cached,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
        allow_tool_pruning=True,
        allow_system_trim=True,
        allow_cache_control=True,
    )
    assert check.ok, check.reason


# -- 4. Stateful /v1/responses delta continuation + 4xx fallback -------------


def test_responses_stateful_delta_multi_turn_and_4xx_fallback(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text("def add(a, b):\n    return a + b\n", encoding="utf-8")
    large_out = (
        "\n".join(f"test_case_{i:03d} PASSED" for i in range(60)) + "\n<exit-code>0</exit-code>"
    )
    captured: list[dict[str, Any]] = []
    mode = {"fail_delta": False, "stream": False}

    def handler(req: httpx2.Request) -> httpx2.Response:
        body = json.loads(req.content.decode("utf-8"))
        captured.append(body)
        if mode["fail_delta"] and "previous_response_id" in body:
            return httpx2.Response(
                400, json={"error": {"message": "previous_response_id not supported"}}
            )
        rid = f"resp_{len(captured):03d}"
        if mode["stream"]:
            evt1 = {
                "type": "response.created",
                "response": {"id": rid, "status": "in_progress"},
            }
            evt2 = {
                "type": "response.completed",
                "response": {
                    "id": rid,
                    "usage": {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55},
                },
            }
            sse = f"data: {json.dumps(evt1)}\n\ndata: {json.dumps(evt2)}\n\ndata: [DONE]\n\n"
            return httpx2.Response(
                200,
                content=sse.encode(),
                headers={"content-type": "text/event-stream"},
            )
        return httpx2.Response(
            200,
            json={
                "id": rid,
                "object": "response",
                "output": [],
                "usage": {"input_tokens": 50, "output_tokens": 5, "total_tokens": 55},
            },
        )

    rec_path = tmp_path / "resp.jsonl"
    cfg = InterceptorConfig(
        upstream_url="https://upstream.test/v1/responses",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        prune_tools=True,
        stateful_responses=True,
        recovery_surface="mcp",
        record_path=rec_path,
    )
    app = RequestInterceptor(cfg, transport=httpx2.MockTransport(handler)).app()

    t0 = {
        "model": "m",
        "instructions": "You are a coding assistant.",
        "input": [{"role": "user", "content": "Check calc.py"}],
    }
    t1 = {
        **t0,
        "input": [
            *t0["input"],
            {
                "type": "function_call",
                "call_id": "fc1",
                "name": "bash",
                "arguments": '{"command":"run"}',
            },
            {"type": "function_call_output", "call_id": "fc1", "output": large_out},
        ],
    }
    t2 = {
        **t0,
        "input": [
            *t1["input"],
            {
                "type": "function_call",
                "call_id": "fc2",
                "name": "bash",
                "arguments": '{"command":"run"}',
            },
            {"type": "function_call_output", "call_id": "fc2", "output": large_out},
        ],
    }
    t3 = {
        **t0,
        "input": [
            *t2["input"],
            {"role": "user", "content": "Summarize"},
        ],
    }

    async def exercise() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            r0 = await client.post("/v1/responses", json=t0)
            assert r0.status_code == 200
            r1 = await client.post("/v1/responses", json=t1)
            assert r1.status_code == 200
            # SSE streaming turn captures resp_002 cleanly for the next delta
            mode["stream"] = True
            r2 = await client.post("/v1/responses", json={**t2, "stream": True})
            assert r2.status_code == 200
            mode["stream"] = False
            mode["fail_delta"] = True
            # t3 uses previous_response_id="resp_003" and receives 400 -> disables stateful for t4
            r3 = await client.post("/v1/responses", json=t3)
            assert r3.status_code == 400
            mode["fail_delta"] = False
            t4 = {**t0, "input": [*t3["input"], {"role": "user", "content": "Retry full"}]}
            r4 = await client.post("/v1/responses", json=t4)
            assert r4.status_code == 200

    _run(exercise())
    assert len(captured) == 5
    # Turn 0 sent full grounded Turn-0 user message, no previous_response_id
    assert "previous_response_id" not in captured[0]
    assert len(captured[0]["input"]) == 1
    # Turn 1 sent ONLY delta (function_call + function_call_output) referencing resp_001
    assert captured[1]["previous_response_id"] == "resp_001"
    assert len(captured[1]["input"]) == 2
    # Turn 2 (SSE) sent ONLY delta referencing resp_002
    assert captured[2]["previous_response_id"] == "resp_002"
    assert len(captured[2]["input"]) == 2
    # Turn 3 sent delta referencing resp_003 (stream-captured!) and got 400
    assert captured[3]["previous_response_id"] == "resp_003"
    # Turn 4 automatically fell back to full input (no previous_response_id) after 400
    assert "previous_response_id" not in captured[4]
    assert len(captured[4]["input"]) == 7

    recs = [json.loads(line) for line in rec_path.read_text(encoding="utf-8").splitlines()]
    assert recs[0]["stateful_delta_used"] is False
    assert recs[1]["stateful_delta_used"] is True
    assert recs[2]["stateful_delta_used"] is True
    assert recs[4]["stateful_delta_used"] is False


# -- 5. CLI Tier 2 flags default safe and opt-in -----------------------------


def test_cli_tier2_flags_default_safe_and_opt_in(tmp_path: Path, monkeypatch: Any) -> None:
    from terse import cli

    seen: list[InterceptorConfig] = []
    monkeypatch.setattr("terse.interceptor.run_interceptor", lambda cfg: seen.append(cfg))

    chat_base = [
        "intercept",
        "--upstream",
        "https://upstream.test/v1/chat/completions",
        "--workspace",
        str(tmp_path),
        "--optimize",
        "--recovery-surface",
        "mcp",
    ]
    assert cli.main(chat_base) == 0
    assert seen[-1].trim_system_prompt is False
    assert seen[-1].protocol_caching is False
    assert seen[-1].stateful_responses is False

    # Anthropic URL auto-enables lossless protocol_caching under --optimize
    anth_base = [
        "intercept",
        "--upstream",
        "https://api.anthropic.com/v1/messages",
        "--workspace",
        str(tmp_path),
        "--optimize",
        "--recovery-surface",
        "mcp",
    ]
    assert cli.main(anth_base) == 0
    assert seen[-1].protocol_caching is True
    assert seen[-1].trim_system_prompt is False

    # Explicit Tier-2 opt-in flags enable trim_system_prompt & stateful_responses
    assert (
        cli.main([*chat_base, "--trim-system-prompt", "--stateful-responses", "--protocol-caching"])
        == 0
    )
    assert seen[-1].trim_system_prompt is True
    assert seen[-1].stateful_responses is True
    assert seen[-1].protocol_caching is True
