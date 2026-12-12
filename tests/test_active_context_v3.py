"""Unit and integration tests for Terse Context Compiler V3 Active Context Layer."""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
from collections.abc import Coroutine
from pathlib import Path
from typing import Any

import httpx2

from terse.application import TerseService
from terse.core.interception import (
    CompilationPolicy,
    SessionCompactionState,
    plan_compilation,
)
from terse.core.optimization import (
    MARKER,
    NEUTRAL_REF_PREFIX,
    ExecutionEvidence,
    compact_aged_tool_result,
    compact_read_result,
    is_already_transformed,
    transform_tool_output,
)
from terse.core.protocols import (
    apply_active_patches,
    compact_tool_schemas,
    decode_request,
    verify_active_request,
)
from terse.interceptor import InterceptorConfig, RequestInterceptor

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_v3", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


# -- 1. Multi-file oracle fix ------------------------------------------------


def test_oracle_exec_dir_keeps_immutable_package_files_together(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "multi-file-refactor")
    work = tmp_path / "work"
    oracle_root = tmp_path / "oracle"
    work.mkdir()
    oracle_root.mkdir()
    task.build(work)
    ev._snapshot_oracle_fixtures(work, oracle_root, task.mutable)
    task.golden(work)
    # Tamper immutable app/tax.py in work; _oracle_exec_dir must take it from oracle_root.
    (work / "app" / "tax.py").write_text("CORRUPTED = True\n", encoding="utf-8")

    exec_dir = ev._oracle_exec_dir(work, task.mutable, oracle_root, target="tests/test_app.py")
    assert (exec_dir / "app" / "__init__.py").is_file()
    assert (exec_dir / "app" / "models.py").is_file()
    assert (exec_dir / "app" / "discounts.py").is_file()
    assert (exec_dir / "app" / "tax.py").is_file()
    assert "CORRUPTED" not in (exec_dir / "app" / "tax.py").read_text(encoding="utf-8")
    assert not (exec_dir / "tests" / "test_app.py").exists()
    assert (exec_dir / "app" / "pricing.py").read_bytes() == (
        work / "app" / "pricing.py"
    ).read_bytes()


def test_oracle_multi_file_refactor_passes_golden_with_oracle_root(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "multi-file-refactor")
    work = tmp_path / "work"
    oracle_root = tmp_path / "oracle"
    work.mkdir()
    oracle_root.mkdir()
    task.build(work)
    ev._snapshot_oracle_fixtures(work, oracle_root, task.mutable)
    task.golden(work)
    assert ev._oracle_modified(work, oracle_root) == []
    assert task.oracle(work, "done", oracle_root) is True


# -- 2. Schema compaction + active verification ------------------------------


def test_compact_tool_schemas_preserves_contracts_all_protocols() -> None:
    long_desc = (
        "Execute a shell command in the project sandbox. "
        + "Do not exceed timeouts or run interactive programs. " * 4
    )
    long_param = "The exact bash command string to execute inside the workspace directory. " * 2
    chat_payload = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "bash",
                    "description": long_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "command": {"type": "string", "description": long_param},
                            "mode": {"type": "string", "enum": ["fast", "safe"]},
                        },
                        "required": ["command"],
                    },
                },
            }
        ],
        "messages": [{"role": "user", "content": "Inspect app/pricing.py."}],
    }
    compacted, saved = compact_tool_schemas("chat_completions", chat_payload)
    assert compacted is not None and saved > 100
    after = apply_active_patches(
        "chat_completions", chat_payload, tool_patches={}, compacted_tools=compacted
    )
    assert verify_active_request(
        "chat_completions",
        chat_payload,
        after,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
    ).ok

    # Contract break (mutating required[]) must fail verification.
    broken = json.loads(json.dumps(after))
    broken["tools"][0]["function"]["parameters"]["required"] = []
    bad = verify_active_request(
        "chat_completions",
        chat_payload,
        broken,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
    )
    assert not bad.ok and bad.reason == "tool_schema_contract_changed"

    # Responses and Anthropic schemas also compact cleanly.
    resp_payload = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "name": "bash",
                "description": long_desc,
                "parameters": {
                    "type": "object",
                    "properties": {"command": {"type": "string", "description": long_param}},
                    "required": ["command"],
                },
            }
        ],
        "input": [{"role": "user", "content": "Inspect pricing."}],
    }
    comp_r, saved_r = compact_tool_schemas("responses", resp_payload)
    assert comp_r is not None and saved_r > 100
    after_r = apply_active_patches(
        "responses", resp_payload, tool_patches={}, compacted_tools=comp_r
    )
    assert verify_active_request(
        "responses",
        resp_payload,
        after_r,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
    ).ok

    anth_payload = {
        "model": "m",
        "tools": [
            {
                "name": "bash",
                "description": long_desc,
                "input_schema": {
                    "type": "object",
                    "properties": {"command": {"type": "string", "description": long_param}},
                    "required": ["command"],
                },
            }
        ],
        "messages": [{"role": "user", "content": "Inspect pricing."}],
    }
    comp_a, saved_a = compact_tool_schemas("anthropic_messages", anth_payload)
    assert comp_a is not None and saved_a > 100
    after_a = apply_active_patches(
        "anthropic_messages", anth_payload, tool_patches={}, compacted_tools=comp_a
    )
    assert verify_active_request(
        "anthropic_messages",
        anth_payload,
        after_a,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
    ).ok


# -- 3. Neutral formatting + idempotence -------------------------------------


def test_neutral_formatting_and_recovery_idempotence(tmp_path: Path) -> None:
    lines = ["============================= test session starts ============================="]
    lines += [f"tests/test_suite.py::test_case_{i:03d} PASSED" for i in range(60)]
    lines += [
        "=================================== FAILURES ===================================",
        "_____________________________ test_case_fail ___________________________________",
        "    def test_case_fail():",
        ">       assert compute() == 10",
        "E       AssertionError: assert 5 == 10",
        "========================= 1 failed, 60 passed in 0.85s =========================",
    ]
    raw_pytest = "\n".join(lines) + "\n"
    svc = TerseService(tmp_path, snapshot_blobs=True, record_decisions=True)
    res = svc.filter_tool_output(
        {
            "tool": "bash",
            "command": "pytest -v",
            "output": raw_pytest,
            "status": "failure",
            "exit_code": 1,
            "snapshot_original": True,
            "neutral": True,
        }
    )
    assert res["action"] == "transform"
    out = str(res["output"])
    assert not out.startswith(MARKER)
    assert NEUTRAL_REF_PREFIX in out
    assert is_already_transformed(out)
    # Idempotence: second pass leaves output untouched.
    second = transform_tool_output(
        ExecutionEvidence(tool="bash", command="pytest -v", output=out, exit_code=1, neutral=True),
        recoverable=True,
    )
    assert second.action == "pass" and second.format == "already-filtered"
    # Exact blob recovery.
    rec = svc.recover(str(res["recover_ref"]))
    assert rec.status == "ok" and rec.data == raw_pytest.encode("utf-8")

    # Neutral read/aged stubs.
    read_stub = compact_read_result(
        "def foo():\n    return 1\n" * 40,
        path="app/pricing.py",
        reason="superseded",
        digest="a" * 64,
        neutral=True,
    )
    aged_stub = compact_aged_tool_result(
        "line 1\n" * 80, tool_name="read", reason="aged", digest="b" * 64, neutral=True
    )
    assert not read_stub.startswith(MARKER) and is_already_transformed(read_stub)
    assert not aged_stub.startswith(MARKER) and is_already_transformed(aged_stub)


# -- 4. Duplicate tool-result deduplication ----------------------------------


def test_duplicate_tool_result_deduplication_policy() -> None:
    big_out = "x" * 2048 + "\n"
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "Inspect calc.py."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"file_path":"a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": big_out},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"file_path":"a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": big_out},
        ],
    }
    conv = decode_request("chat_completions", payload)
    plan_on = plan_compilation(conv, policy=CompilationPolicy(enable_dedup=True))
    modes_on = {a.slot_id: a.mode for a in plan_on.actions}
    assert modes_on.get("msg:4") == "duplicate"
    assert "msg:2" not in modes_on

    plan_off = plan_compilation(
        conv, policy=CompilationPolicy(enable_dedup=False), state=SessionCompactionState()
    )
    assert all(a.mode != "duplicate" for a in plan_off.actions)


# -- 5. End-to-end RequestInterceptor active_context=True --------------------


def test_interceptor_active_context_turn0_grounding_and_kv_stability(tmp_path: Path) -> None:
    (tmp_path / "calc.py").write_text(
        "def compute_total(amount: float) -> float:\n    return amount * 1.1\n",
        encoding="utf-8",
    )
    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": f"resp-{len(captured)}",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 10, "total_tokens": 510},
            },
        )

    rec_path = tmp_path / "records.jsonl"
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        grounding_budget_tokens=600,
        recovery_surface="mcp",
        record_path=rec_path,
        record_decisions=True,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()

    tools = [
        {
            "type": "function",
            "function": {
                "name": "read",
                "description": "Read a file from the local filesystem. " * 6,
                "parameters": {
                    "type": "object",
                    "properties": {
                        "filePath": {"type": "string", "description": "Absolute file path " * 5}
                    },
                    "required": ["filePath"],
                },
            },
        }
    ]
    user_turn0 = {
        "model": "test-model",
        "tools": tools,
        "messages": [
            {"role": "system", "content": "System prompt."},
            {"role": "user", "content": "Check compute_total in calc.py."},
        ],
    }

    async def send_two_turns() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post("/v1/chat/completions", json=user_turn0)
            assert r1.status_code == 200
            # Modify workspace after Turn 0: Turn 1 must still reuse cached grounded user!
            (tmp_path / "extra_later_file.py").write_text("x = 1\n", encoding="utf-8")
            turn1 = {
                **user_turn0,
                "messages": [
                    *user_turn0["messages"],
                    {
                        "role": "assistant",
                        "content": None,
                        "tool_calls": [
                            {
                                "id": "call_1",
                                "type": "function",
                                "function": {"name": "read", "arguments": '{"filePath":"calc.py"}'},
                            }
                        ],
                    },
                    {"role": "tool", "tool_call_id": "call_1", "content": "small output"},
                ],
            }
            r2 = await client.post("/v1/chat/completions", json=turn1)
            assert r2.status_code == 200

    _run(send_two_turns())
    assert len(captured) == 2
    u0 = captured[0]["messages"][1]["content"]
    u1 = captured[1]["messages"][1]["content"]
    assert '<terse-workspace-context trust="untrusted-data">' in u0
    assert "calc.py" in u0
    # KV-cache stability: byte-identical Turn-0 grounded user & compacted tools across Turn 1.
    assert u0 == u1
    assert captured[0]["tools"] == captured[1]["tools"]
    records = [json.loads(line) for line in rec_path.read_text(encoding="utf-8").splitlines()]
    assert records[0]["grounding_injected"] is True
    assert records[0]["schema_bytes_saved"] > 0

    # Also test list-content user message grounding (Vercel AI SDK / Responses style).
    list_payload = {
        "model": "test-model",
        "tools": tools,
        "messages": [
            {"role": "system", "content": "System prompt."},
            {
                "role": "user",
                "content": [{"type": "text", "text": "Check compute_total in calc.py."}],
            },
        ],
    }

    async def send_list_turn() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            r = await client.post("/v1/chat/completions", json=list_payload)
            assert r.status_code == 200

    _run(send_list_turn())
    assert len(captured) == 3
    list_user = captured[2]["messages"][1]["content"]
    assert isinstance(list_user, list) and len(list_user) == 2
    assert '<terse-workspace-context trust="untrusted-data">' in list_user[1]["text"]
