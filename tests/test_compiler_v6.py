"""Unit and integration tests for Terse Context Compiler V6 (Tier 1 optimizations)."""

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
from terse.core.interception import CompilationPolicy, SessionCompactionState, plan_compilation
from terse.core.optimization import (
    NEUTRAL_REF_PREFIX,
    compact_file_list,
    structural_fold_read_result,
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
    "eval_paired_v6", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def _run[T](coro: Coroutine[Any, Any, T]) -> T:
    return asyncio.run(coro)


def _wrap_opencode_read(raw_src: str) -> str:
    lines = raw_src.splitlines()
    numbered = [f"{i:05d}| {ln}" for i, ln in enumerate(lines, start=1)]
    return "\n".join(["<file>", *numbered, f"(End of file - total {len(lines)} lines)", "</file>"])


# -- 1. Precondition preservation under ultra schema compaction -------------


def test_compact_tool_schemas_preserves_edit_read_before_edit_precondition() -> None:
    edit_desc = (
        "Performs exact string replacements in files on disk. Usage rules: "
        "You must use your Read tool at least once in the conversation before editing "
        "any file with this tool. Provide exact matching oldString context."
    )
    write_desc = (
        "Writes content to a file on the local filesystem cleanly. "
        "Must view existing file first before overwriting it."
    )
    payload: dict[str, Any] = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "edit",
                    "description": edit_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filePath": {"type": "string", "description": "Target path"},
                            "oldString": {"type": "string", "description": "Old string"},
                            "newString": {"type": "string", "description": "New string"},
                        },
                        "required": ["filePath", "oldString", "newString"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "write",
                    "description": write_desc,
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filePath": {"type": "string", "description": "Target path"},
                            "content": {"type": "string", "description": "File body"},
                        },
                        "required": ["filePath", "content"],
                    },
                },
            },
        ],
        "messages": [{"role": "user", "content": "Fix calc.py"}],
    }
    for proto, wrap in (
        (
            "chat_completions",
            lambda tools: {"model": "m", "tools": tools, "messages": payload["messages"]},
        ),
        (
            "responses",
            lambda tools: {
                "model": "m",
                "tools": [
                    {
                        "type": "function",
                        "name": t["function"]["name"],
                        "description": t["function"]["description"],
                        "parameters": t["function"]["parameters"],
                    }
                    for t in tools
                ],
                "input": [{"role": "user", "content": "Fix calc.py"}],
            },
        ),
        (
            "anthropic_messages",
            lambda tools: {
                "model": "m",
                "tools": [
                    {
                        "name": t["function"]["name"],
                        "description": t["function"]["description"],
                        "input_schema": t["function"]["parameters"],
                    }
                    for t in tools
                ],
                "messages": [{"role": "user", "content": "Fix calc.py"}],
            },
        ),
    ):
        proto_payload = wrap(payload["tools"])
        compacted, saved = compact_tool_schemas(proto, proto_payload, ultra=True)
        assert compacted is not None and saved > 0
        out_edit = (
            compacted[0]["function"]["description"]
            if proto == "chat_completions"
            else compacted[0]["description"]
        )
        out_write = (
            compacted[1]["function"]["description"]
            if proto == "chat_completions"
            else compacted[1]["description"]
        )
        assert "read" in out_edit.lower() and "before edit" in out_edit.lower()
        assert len(out_edit) < len(edit_desc)
        assert "view" in out_write.lower() and "before overwrit" in out_write.lower()
        assert len(out_write) < len(write_desc)

        patched = apply_active_patches(
            proto, proto_payload, tool_patches={}, compacted_tools=compacted
        )
        check = verify_active_request(
            proto,
            proto_payload,
            patched,
            patched_tool_slots=frozenset(),
            tools_compacted=True,
        )
        assert check.ok, check.reason


# -- 2. Compact workspace file map & Turn-0 sibling diversity ---------------


def test_compact_file_list_and_grounding_sibling_diversity(tmp_path: Path) -> None:
    paths = ["a.py", *[f"pkg/mod_{i:02d}.py" for i in range(10)], "z.py"]
    assert compact_file_list(paths) == "a.py, pkg/mod_00.py..pkg/mod_09.py (10 files), z.py"

    ws_compile = tmp_path / "compile"
    t_compile = next(t for t in ev.TASKS if t.task_id == "compile-context")
    t_compile.build(ws_compile)
    pack_compile, _ = TerseService(ws_compile).build_grounding_pack_with_meta(
        t_compile.prompt, budget_tokens=1200
    )
    assert pack_compile is not None
    assert "pkg/module_00.py..pkg/module_29.py (30 files)" in pack_compile
    assert "pkg/pricing.py" in pack_compile

    ws_vtf = tmp_path / "vtf"
    t_vtf = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    t_vtf.build(ws_vtf)
    pack_vtf, _ = TerseService(ws_vtf).build_grounding_pack_with_meta(
        t_vtf.prompt, budget_tokens=1200
    )
    assert pack_vtf is not None
    assert "test_apply_fee_pct" in pack_vtf
    assert "apply_fee" in pack_vtf
    assert "similar items _helper_scale_" in pack_vtf
    assert "similar items test_smoke_case_" in pack_vtf

    ws_inv = tmp_path / "inv"
    t_inv = next(t for t in ev.TASKS if t.task_id == "investigate-failure")
    t_inv.build(ws_inv)
    pack_inv, _ = TerseService(ws_inv).build_grounding_pack_with_meta(
        t_inv.prompt, budget_tokens=1200
    )
    assert pack_inv is not None
    assert "test_alloc" in pack_inv
    assert "similar items test_pad_" in pack_inv


# -- 3. Indentation-based Python fallback for partial slices -----------------


def test_partial_python_slice_falls_back_to_line_folding() -> None:
    # Starts mid-expression (invalid Python at top), so ast.parse raises SyntaxError.
    partial_py = (
        "    indented_dangling_call_arg=True,\n"
        ")\n\n"
        + "\n".join(
            f"def test_smoke_case_{i:03d}():\n    assert {i} + 1 == {i + 1}\n" for i in range(20)
        )
        + "\ndef test_apply_fee_pct():\n    assert 220 == 220\n"
    )
    folded = structural_fold_read_result(
        _wrap_opencode_read(partial_py),
        path="tests/test_calc_engine.py",
        digest="c" * 64,
        query_terms=("apply_fee",),
    )
    assert folded is not None
    assert "20 similar functions (test_smoke_case_000..test_smoke_case_019) omitted" in folded
    assert "def test_apply_fee_pct():" in folded
    assert NEUTRAL_REF_PREFIX in folded


# -- 4. Volatile dedup & command supersession (edit-aware + KV epochs) -------


def _make_pytest_output(passed: int, duration: str, *, failed_line: str = "") -> str:
    pad = "\n".join(f"test_suite.py::test_case_{i:03d} PASSED [ {i % 100:2d}%]" for i in range(30))
    footer = f"=== {passed} passed in {duration} ==="
    if failed_line:
        footer = (
            f"FAILED test_suite.py::{failed_line}\n=== 1 failed, {passed} passed in {duration} ==="
        )
    return f"=== test session starts ===\n{pad}\n{footer}\n"


def test_volatile_dedup_and_command_supersession_respect_edits_and_kv_epochs() -> None:
    pytest_t0 = _make_pytest_output(30, "0.12s")
    pytest_t1_volatile = _make_pytest_output(30, "0.49s")
    pytest_t3_after_edit = _make_pytest_output(30, "0.51s")

    # Without an edit, t1 is detected as volatile-normalized duplicate of t0
    no_edit_payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "Run pytest"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c0",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"pytest -v"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c0", "content": pytest_t0},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"pytest -v"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c1", "content": pytest_t1_volatile},
        ],
    }
    conv_no_edit = decode_request("chat_completions", no_edit_payload)
    plan_dup = plan_compilation(
        conv_no_edit,
        policy=CompilationPolicy(
            enable_structured_shell_status=True,
            enable_volatile_dedup=True,
            enable_command_supersession=True,
        ),
    )
    by_slot = {a.slot_id: a for a in plan_dup.actions}
    assert by_slot["msg:4"].mode == "duplicate"
    assert by_slot["msg:2"].mode == "emission_shell"

    # With an intervening edit, the newer run is NOT duplicate; older committed run
    # becomes a supersession retro candidate held as reuse until watermark is met.
    edit_payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "Fix bug and verify"},
            no_edit_payload["messages"][1],
            no_edit_payload["messages"][2],
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "e1",
                        "type": "function",
                        "function": {"name": "edit", "arguments": '{"filePath":"calc.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "e1", "content": "edited calc.py"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "c2",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"pytest -v"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "c2", "content": pytest_t3_after_edit},
        ],
    }
    conv_edit = decode_request("chat_completions", edit_payload)
    big_stub = "terse-filtered: pytest prior output\n" + ("context line\n" * 90)
    assert len(big_stub.encode("utf-8")) > 1024
    import hashlib

    d0 = hashlib.sha256(pytest_t0.encode("utf-8")).hexdigest()[:16]
    state = SessionCompactionState(committed_slots=(("msg:2", d0, big_stub),))

    # Below watermark: committed slot stays `reuse` for KV-cache stability
    below = plan_compilation(
        conv_edit,
        policy=CompilationPolicy(
            epoch_watermark_tokens=5000,
            enable_structured_shell_status=True,
            enable_volatile_dedup=True,
            enable_command_supersession=True,
        ),
        state=state,
    )
    below_map = {a.slot_id: a for a in below.actions}
    assert below.epoch_triggered is False
    assert below_map["msg:2"].mode == "reuse"
    assert below_map["msg:6"].mode == "emission_shell"

    # At/above watermark: epoch triggers and msg:2 upgrades to supersession
    above = plan_compilation(
        conv_edit,
        policy=CompilationPolicy(
            epoch_watermark_tokens=150,
            enable_structured_shell_status=True,
            enable_volatile_dedup=True,
            enable_command_supersession=True,
        ),
        state=state,
    )
    above_map = {a.slot_id: a for a in above.actions}
    assert above.epoch_triggered is True
    assert above_map["msg:2"].mode == "supersession"
    assert above_map["msg:2"].reason == "superseded_by_later_command"
    assert above_map["msg:6"].mode == "emission_shell"


# -- 5. End-to-end V6 interceptor command supersession & CLI watermark -------


def test_interceptor_v6_end_to_end_command_supersession_and_cli_watermark(
    tmp_path: Path, monkeypatch: Any
) -> None:
    from terse import cli

    seen: list[InterceptorConfig] = []
    monkeypatch.setattr("terse.interceptor.run_interceptor", lambda cfg: seen.append(cfg))
    base_args = [
        "intercept",
        "--upstream",
        "https://upstream.test/v1/chat/completions",
        "--workspace",
        str(tmp_path),
    ]
    assert cli.main(base_args) == 0
    assert seen[-1].epoch_watermark_tokens == 6000

    assert cli.main([*base_args, "--optimize", "--recovery-surface", "mcp"]) == 0
    assert seen[-1].epoch_watermark_tokens == 1800

    assert (
        cli.main(
            [
                *base_args,
                "--optimize",
                "--recovery-surface",
                "mcp",
                "--epoch-watermark-tokens",
                "3200",
            ]
        )
        == 0
    )
    assert seen[-1].epoch_watermark_tokens == 3200

    # End-to-end ASGI supersession of verbose shell command once epoch watermark hits
    (tmp_path / "calc.py").write_text("def f():\n    return 1\n", encoding="utf-8")
    large_unknown_t0 = "\n".join(f"log step {i:03d}: intermediate build detail" for i in range(60))
    large_unknown_t2 = "\n".join(f"log step {i:03d}: final verification detail" for i in range(60))

    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": f"r-{len(captured)}",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 120, "completion_tokens": 10, "total_tokens": 130},
            },
        )

    rec_path = tmp_path / "v6.jsonl"
    cfg = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        prune_tools=True,
        epoch_watermark_tokens=200,
        recovery_surface="mcp",
        record_path=rec_path,
    )
    app = RequestInterceptor(cfg, transport=httpx2.MockTransport(handler)).app()
    payload = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "Check calc.py"},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "s0",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"check-app"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "s0", "content": large_unknown_t0},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "s1",
                        "type": "function",
                        "function": {"name": "bash", "arguments": '{"command":"check-app"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "s1", "content": large_unknown_t2},
        ],
    }

    async def send() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            resp = await client.post("/v1/chat/completions", json=payload)
            assert resp.status_code == 200

    _run(send())
    assert len(captured) == 1
    superseded_msg = captured[0]["messages"][2]["content"]
    latest_msg = captured[0]["messages"][4]["content"]
    assert "superseded_by_later_command" in superseded_msg
    assert NEUTRAL_REF_PREFIX in superseded_msg
    assert latest_msg == large_unknown_t2

    # Exact blob recovery works on the superseded command output
    svc = TerseService(tmp_path)
    ref_line = next(ln for ln in superseded_msg.splitlines() if "ref=blob:" in ln)
    blob_ref = "blob:" + ref_line.split("ref=blob:", 1)[1].split("]", 1)[0]
    recovered = svc.recover(blob_ref)
    assert recovered.status == "ok" and recovered.data == large_unknown_t0.encode("utf-8")
