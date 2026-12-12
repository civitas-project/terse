"""Tests for Terse Context Compiler V2 algorithms and targeted recovery."""

from __future__ import annotations

import asyncio
import json
import os
import sys
from pathlib import Path
from typing import Any

import httpx2
import pytest

from terse.application import TerseService
from terse.cli import main as cli_main
from terse.core.interception import (
    CompilationPolicy,
    SessionCompactionState,
    plan_compilation,
)
from terse.core.optimization import (
    MARKER,
    ExecutionEvidence,
    compact_aged_tool_result,
    compact_read_result,
    extract_query_terms,
    transform_tool_output,
)
from terse.core.protocols import decode_request
from terse.interceptor import InterceptorConfig, RequestInterceptor


def _run(coro: Any) -> Any:
    return asyncio.run(coro)


def test_extract_query_terms_is_deterministic_and_bounded() -> None:
    terms = extract_query_terms(
        [
            "Find 'zebra_quota' in `pkg/pricing.py` and check FooBarBaz and Foo::bar.",
            "Ignore 'the' and 'zebra_quota' duplicate.",
        ],
        max_terms=6,
    )
    assert "zebra_quota" in terms
    assert "pkg/pricing.py" in terms
    assert "foobarbaz" in terms
    assert "foo::bar" in terms
    assert "the" not in terms
    assert len(terms) <= 6


def test_query_conditioned_pytest_filter_preserves_target_without_losing_reduction() -> None:
    pad = "\n".join(f"test_suite.py::test_pad_{i:03d} PASSED" for i in range(80))
    output = (
        "============================= test session starts ==============================\n"
        "test_suite.py::test_zebra_quota_marker PASSED\n"
        f"{pad}\n"
        "test_suite.py::test_final_check FAILED\n"
        "FAILED test_suite.py::test_final_check - assert 1 == 2\n"
        "========================= 1 failed, 81 passed in 0.12s =========================\n"
    )
    terms = extract_query_terms(
        ["Reply with the exact name of the passed test whose name contains 'zebra_quota'."]
    )
    evidence = ExecutionEvidence(
        tool="bash",
        command="python3 -m pytest -v test_suite.py .",
        output=output,
        exit_code=1,
        status="failure",
        query_terms=terms,
    )
    result = transform_tool_output(evidence, recoverable=True)
    assert result.action == "transform"
    assert "test_zebra_quota_marker" in result.output
    assert "FAILED test_suite.py::test_final_check" in result.output
    assert len(result.output) < 0.25 * len(output)


def test_query_conditioned_filter_skips_non_selective_filename_terms() -> None:
    pad = "\n".join(f"test_alloc.py::test_pad_{i:03d} PASSED" for i in range(60))
    output = (
        "============================= test session starts ==============================\n"
        f"{pad}\n"
        "FAILED test_alloc.py::test_alloc - assert 112 == 128\n"
        "========================= 1 failed, 60 passed in 0.10s =========================\n"
    )
    terms = extract_query_terms(["Run python3 -m pytest -v test_alloc.py ."])
    result = transform_tool_output(
        ExecutionEvidence(
            tool="bash",
            command="python3 -m pytest -v test_alloc.py .",
            output=output,
            exit_code=1,
            status="failure",
            query_terms=terms,
        ),
        recoverable=True,
    )
    assert result.action == "transform"
    assert "test_pad_000" not in result.output
    assert len(result.output) < 0.20 * len(output)


def test_grep_filter_groups_by_file_and_keeps_query_matches() -> None:
    lines = [f"src/mod_{i // 10}.py:{i + 1}:def helper_{i}(): pass" for i in range(40)]
    lines.insert(15, "src/mod_1.py:99:def calculate_discount(price): return price")
    output = "\n".join(lines) + "\n"
    result = transform_tool_output(
        ExecutionEvidence(
            tool="bash",
            command="rg -n def src/",
            output=output,
            exit_code=0,
            status="success",
            query_terms=("calculate_discount",),
        ),
        recoverable=True,
    )
    assert result.action == "transform"
    assert result.format == "grep"
    assert "calculate_discount" in result.output
    assert "more matches in" in result.output


def test_targeted_recover_supports_pattern_line_range_and_telemetry(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    service = TerseService(tmp_path, snapshot_blobs=True, record_decisions=True, eval_run_id="r-1")
    lines = [f"line_{i:03d}_ok" for i in range(1, 81)]
    lines[41] = "def test_zebra_quota_marker(): return True"
    raw = ("\n".join(lines) + "\n").encode("utf-8")
    digest = service.store.put_blob(
        raw, ref_id="tool-output", relpath="<tool-output>", expires_at=9_999_999_999.0
    )
    ref = f"blob:{digest}"

    pat = service.recover(ref, pattern="zebra_quota", context_lines=1)
    assert pat.status == "ok"
    assert pat.text is not None
    assert "L42: def test_zebra_quota_marker(): return True" in pat.text
    assert "L41: line_041_ok" in pat.text
    assert "L43: line_043_ok" in pat.text
    assert "L1:" not in pat.text

    ranged = service.recover(ref, line_start=10, line_end=12)
    assert ranged.status == "ok"
    assert ranged.text == "L10: line_010_ok\nL11: line_011_ok\nL12: line_012_ok\n"

    capped = service.recover(ref, line_start=1, line_end=80, max_bytes=40)
    assert capped.status == "ok"
    assert capped.data is not None and len(capped.data) <= 40
    assert "truncated=true" in capped.diagnostics

    zero_match = service.recover(ref, pattern="does_not_exist_anywhere")
    assert zero_match.status == "ok"
    assert zero_match.text == ""
    assert "matched_lines=0" in zero_match.diagnostics

    conflict = service.recover(ref, start=0, end=10, line_start=1)
    assert conflict.status == "unavailable"

    events = service.store.list_usage_events(kind="recovery")
    assert len(events) >= 4
    assert all(e["run_id"] == "r-1" for e in events)
    assert events[0]["targeted"] is True

    # CLI targeted recover smoke
    rc = cli_main(
        [
            "recover",
            "--workspace",
            str(tmp_path),
            "--ref",
            ref,
            "--pattern",
            "zebra_quota",
            "--context-lines",
            "0",
            "--json",
        ]
    )
    assert rc == 0
    cli_payload = json.loads(capsys.readouterr().out)
    assert cli_payload["status"] == "ok"
    assert "L42: def test_zebra_quota_marker(): return True" in cli_payload["text"]

    # Real MCP stdio targeted recover smoke with --eval-run-id
    from mcp import ClientSession
    from mcp.client.stdio import StdioServerParameters, stdio_client

    async def call_mcp_recover() -> dict[str, Any]:
        params = StdioServerParameters(
            command=sys.executable,
            args=["-m", "terse", "mcp", "--workspace", str(tmp_path), "--eval-run-id", "r-mcp"],
            cwd=str(tmp_path),
        )
        with open(os.devnull, "w", encoding="utf-8") as devnull:
            async with (
                stdio_client(params, errlog=devnull) as (read, write),
                ClientSession(read, write) as session,
            ):
                await session.initialize()
                res = await session.call_tool(
                    "recover", {"ref": ref, "pattern": "zebra_quota", "context_lines": 0}
                )
                if getattr(res, "structuredContent", None):
                    return dict(res.structuredContent)
                return dict(json.loads(res.content[0].text))  # type: ignore[union-attr]

    mcp_out = _run(call_mcp_recover())
    assert mcp_out["status"] == "ok"
    assert "L42:" in str(mcp_out["text"])
    mcp_events = service.store.list_usage_events(kind="recovery")
    assert any(e.get("run_id") == "r-mcp" and e.get("status") == "ok" for e in mcp_events)


def test_targeted_recover_rejects_non_utf8_for_line_slicing(tmp_path: Path) -> None:
    service = TerseService(tmp_path, snapshot_blobs=True)
    digest = service.store.put_blob(
        b"\xff\xfe\x00\x01binary",
        ref_id="tool-output",
        relpath="<tool-output>",
        expires_at=9_999_999_999.0,
    )
    res = service.recover(f"blob:{digest}", pattern="abc")
    assert res.status == "unavailable"
    assert any("utf-8" in d for d in res.diagnostics)


def test_supersession_age_out_and_kv_epoch_watermark(tmp_path: Path) -> None:
    big_file = "\n".join(f"def fn_{i}(x):\n    return x + {i}" for i in range(120)) + "\n"
    payload_turn2: dict[str, object] = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "update app/a.py"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "r1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"app/a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "r1", "content": big_file},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "e1",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": '{"path":"app/a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "e1", "content": "edited"},
        ],
    }
    conv = decode_request("chat_completions", payload_turn2)
    # High watermark defers compaction -> preserves KV cache
    deferred = plan_compilation(conv, policy=CompilationPolicy(epoch_watermark_tokens=5000))
    assert deferred.epoch_triggered is False
    assert deferred.deferred_savings_tokens > 500
    assert deferred.actions == ()

    # When watermark is met, epoch triggers once
    triggered = plan_compilation(conv, policy=CompilationPolicy(epoch_watermark_tokens=500))
    assert triggered.epoch_triggered is True
    assert len(triggered.actions) == 1
    assert triggered.actions[0].mode == "supersession"
    assert triggered.actions[0].slot_id == "msg:3"

    # Next turn reuses the exact same stub bytes -> prefix stays cache-identical
    stub = compact_read_result(big_file, path="app/a.py", reason="superseded", digest="0" * 64)
    assert stub.startswith(MARKER)
    state = SessionCompactionState(
        committed_frontier=triggered.next_frontier,
        committed_slots=(("msg:3", "deadbeef01234567", stub),),
    )
    payload_turn3 = dict(payload_turn2)
    payload_turn3["messages"] = [
        *payload_turn2["messages"],  # type: ignore[misc]
        {"role": "assistant", "content": "checking"},
        {"role": "user", "content": "now check tests"},
    ]
    conv3 = decode_request("chat_completions", payload_turn3)
    reused = plan_compilation(
        conv3, policy=CompilationPolicy(epoch_watermark_tokens=500), state=state
    )
    assert reused.actions[0].mode == "reuse"
    assert reused.actions[0].cached_output == stub


def test_interceptor_supersession_and_reuse_preserve_exact_recovery(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def handler(request: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(request.content))
        return httpx2.Response(
            200,
            json={
                "id": "c1",
                "choices": [{"message": {"content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 2, "total_tokens": 12},
            },
        )

    big_file = "\n".join(f"def fn_{i}(x):\n    return x + {i}" for i in range(160)) + "\n"
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        recovery_surface="cli",
        record_path=tmp_path / "records.jsonl",
        epoch_watermark_tokens=500,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()

    payload = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "sys"},
            {"role": "user", "content": "fix app/a.py"},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "r1",
                        "type": "function",
                        "function": {"name": "read_file", "arguments": '{"path":"app/a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "r1", "content": big_file},
            {
                "role": "assistant",
                "tool_calls": [
                    {
                        "id": "e1",
                        "type": "function",
                        "function": {"name": "edit_file", "arguments": '{"path":"app/a.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "e1", "content": "edited"},
        ],
    }

    async def post_json(body: dict[str, Any]) -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(
            transport=transport, base_url="http://interceptor.test"
        ) as client:
            resp = await client.post("/v1/chat/completions", json=body)
            assert resp.status_code == 200

    _run(post_json(payload))
    first_sent = captured[0]["messages"][3]["content"]
    assert first_sent.startswith(f"{MARKER} tool=read format=read_stub")
    assert len(first_sent) < len(big_file)

    # Extract blob ref and verify exact recovery
    digest = first_sent.split("ref=blob:")[1].split(";")[0]
    svc = TerseService(tmp_path)
    recovered = svc.recover(f"blob:{digest}")
    assert recovered.status == "ok"
    assert recovered.data == big_file.encode("utf-8")

    # Turn 2: prefix slot stays byte-identical via reuse
    payload["messages"].append({"role": "assistant", "content": "done"})
    payload["messages"].append({"role": "user", "content": "verify"})
    _run(post_json(payload))
    second_sent = captured[1]["messages"][3]["content"]
    assert second_sent == first_sent

    # Also verify aged stub formatter directly
    aged_stub = compact_aged_tool_result(
        big_file, tool_name="bash", reason="aged_3_turns", digest=digest, query_terms=("fn_42",)
    )
    assert "format=aged_stub" in aged_stub
    assert "fn_42" in aged_stub
