"""Unit and integration tests for Terse Context Compiler V5 optimizations."""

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
from terse.core.optimization import (
    NEUTRAL_REF_PREFIX,
    is_already_transformed,
    strip_read_wrapper,
    structural_fold_read_result,
)
from terse.core.protocols import (
    apply_active_patches,
    compact_tool_schemas,
    prune_unused_tools,
    verify_active_request,
)
from terse.interceptor import InterceptorConfig, RequestInterceptor

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_v5", REPO / "benchmarks" / "eval_paired.py"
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


# -- 1. Sibling folding in render_grounding_text -----------------------------


def test_grounding_text_folds_repetitive_siblings_and_frees_budget(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    task.build(tmp_path)
    svc = TerseService(tmp_path, snapshot_blobs=True)
    pack, grounded_files = svc.build_grounding_pack_with_meta(task.prompt, budget_tokens=1200)
    assert pack is not None
    assert "calc_engine.py" in pack
    assert "apply_fee" in pack
    assert "total_settlement" in pack
    assert "similar items _helper_scale_" in pack
    assert "similar items test_smoke_case_" in pack
    # Small coding prompt tasks still keep whole L4 grounded_files tracked
    ws2 = tmp_path / "repair"
    ws2.mkdir()
    repair = next(t for t in ev.TASKS if t.task_id == "repair-bug")
    repair.build(ws2)
    svc2 = TerseService(ws2, snapshot_blobs=True)
    pack2, grounded2 = svc2.build_grounding_pack_with_meta(repair.prompt, budget_tokens=1200)
    assert pack2 is not None
    assert ("calc.py", grounded2[0][1]) in grounded2 or any(p == "calc.py" for p, _ in grounded2)


# -- 2. Multi-language structural read folding -------------------------------


def test_structural_fold_read_result_folds_typescript_siblings() -> None:
    handlers = "\n".join(
        f"export async function handleItem{i:02d}(id: number): Promise<number> {{\n"
        f"  return id + {i};\n"
        f"}}\n"
        for i in range(12)
    )
    src = (
        "import { calc } from './calc';\n\n"
        "// comment block\n// line 2\n// line 3\n// line 4\n// line 5\n\n"
        + handlers
        + "\nexport function mainRoute(x: number): number {\n  return calc(x);\n}\n"
    )
    folded = structural_fold_read_result(
        _wrap_opencode_read(src),
        path="src/routes.ts",
        digest="d" * 64,
        query_terms=("mainroute",),
    )
    assert folded is not None
    assert "12 similar functions (handleItem00..handleItem11) omitted" in folded
    assert "export function mainRoute" in folded
    assert "comment/blank lines omitted]" in folded
    assert NEUTRAL_REF_PREFIX in folded


# -- 3. Ultra schema compaction & tool pruning with strict verification ------


def _sample_opencode_payload(prompt: str = "Fix calc.py and run pytest.") -> dict[str, Any]:
    return {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": "Read a file from the local filesystem with optional offset.",
                    "parameters": {
                        "type": "object",
                        "title": "ReadInput",
                        "properties": {
                            "filePath": {"type": "string", "description": "Path to file"},
                            "offset": {"type": "integer", "description": "Line offset to start"},
                        },
                        "required": ["filePath"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "edit",
                    "description": "Edit a file by replacing oldString with newString verbatim.",
                    "parameters": {
                        "type": "object",
                        "properties": {
                            "filePath": {"type": "string", "description": "Target file path"},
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
                    "name": "terse_recover",
                    "description": "Recover exact bytes for a retained blob reference.",
                    "parameters": {
                        "type": "object",
                        "properties": {"ref": {"type": "string", "description": "Blob reference"}},
                        "required": ["ref"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "question",
                    "description": "Ask the user clarifying questions during execution.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "webfetch",
                    "description": "Fetch web page content from a remote HTTP URL.",
                    "parameters": {
                        "type": "object",
                        "properties": {"url": {"type": "string", "description": "Target URL"}},
                        "required": ["url"],
                    },
                },
            },
            {
                "type": "function",
                "function": {
                    "name": "subagent",
                    "description": "Spawn a background subagent to explore tasks in parallel.",
                    "parameters": {"type": "object", "properties": {}},
                },
            },
        ],
        "messages": [{"role": "user", "content": prompt}],
    }


def test_ultra_compaction_and_prune_unused_tools_preserve_contracts() -> None:
    payload = _sample_opencode_payload()
    pruned, pruned_count, kept_names = prune_unused_tools(
        "chat_completions", payload, user_text=payload["messages"][0]["content"]
    )
    assert pruned is not None and pruned_count == 3
    assert kept_names == frozenset({"read", "edit", "terse_recover"})

    compacted, _saved = compact_tool_schemas(
        "chat_completions", {**payload, "tools": pruned}, ultra=True
    )
    assert compacted is not None
    read_fn = compacted[0]["function"]
    assert "title" not in read_fn["parameters"]
    assert "description" not in read_fn["parameters"]["properties"]["filePath"]

    patched = apply_active_patches(
        "chat_completions",
        payload,
        tool_patches={},
        compacted_tools=compacted,
    )
    check = verify_active_request(
        "chat_completions",
        payload,
        patched,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
        allow_tool_pruning=True,
    )
    assert check.ok, check.reason

    # Intent-gated: mention URL & subagent keeps webfetch and subagent
    web_prompt = "Fetch https://example.com and delegate with subagent."
    pruned2, _cnt2, kept2 = prune_unused_tools("chat_completions", payload, user_text=web_prompt)
    assert "webfetch" in kept2 and "subagent" in kept2
    assert "question" not in kept2 and pruned2 is not None

    # Refusing to drop coding tools or terse_recover in verify_active_request
    tampered = apply_active_patches(
        "chat_completions",
        payload,
        tool_patches={},
        compacted_tools=[t for t in payload["tools"] if t["function"]["name"] == "read"],
    )
    bad = verify_active_request(
        "chat_completions",
        payload,
        tampered,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
        allow_tool_pruning=True,
    )
    assert not bad.ok and "protected_tool_pruned" in bad.reason


# -- 4. End-to-end V5 interception: cross-turn grounding_dup & 1KB fold ------


def test_interceptor_v5_grounding_dedup_1kb_fold_and_tool_pruning(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    task.build(tmp_path)
    # Build a >=512B and <=1024B file so Turn-0 grounding includes it verbatim (L4)
    small_file = "\n".join(f"VALUE_{i:02d} = {i}  # config constant line" for i in range(18)) + "\n"
    assert 512 <= len(small_file.encode("utf-8")) <= 1024
    (tmp_path / "app_cfg.py").write_text(small_file, encoding="utf-8")
    wrapped_cfg = _wrap_opencode_read(small_file)
    assert strip_read_wrapper(wrapped_cfg).strip() == small_file.strip()

    calc_engine_src = (tmp_path / "calc_engine.py").read_text(encoding="utf-8")
    assert 1024 <= len(calc_engine_src.encode("utf-8")) < 2048
    wrapped_engine = _wrap_opencode_read(calc_engine_src)

    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": f"r-{len(captured)}",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 200, "completion_tokens": 10, "total_tokens": 210},
            },
        )

    rec_path = tmp_path / "v5.jsonl"
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        prune_tools=True,
        recovery_surface="mcp",
        record_path=rec_path,
        record_decisions=True,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()

    turn0 = _sample_opencode_payload(
        "Update app_cfg.py and calc_engine.py to fix apply_fee bug. Reply fixed."
    )
    turn1 = {
        **turn0,
        "messages": [
            *turn0["messages"],
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_cfg",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"filePath":"app_cfg.py"}'},
                    },
                    {
                        "id": "call_eng",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"filePath":"calc_engine.py"}'},
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_cfg", "content": wrapped_cfg},
            {"role": "tool", "tool_call_id": "call_eng", "content": wrapped_engine},
        ],
    }

    async def send_turns() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.post("/v1/chat/completions", json=turn0)).status_code == 200
            assert (await client.post("/v1/chat/completions", json=turn1)).status_code == 200

    _run(send_turns())
    assert len(captured) == 2
    # Turn 0 pruned question, webfetch, subagent
    assert [t["function"]["name"] for t in captured[0]["tools"]] == [
        "read",
        "edit",
        "terse_recover",
    ]
    # Turn 1 kept byte-identical tools[] and grounded user slot, and compacted both reads!
    assert captured[0]["tools"] == captured[1]["tools"]
    assert captured[0]["messages"][0] == captured[1]["messages"][0]
    t_cfg = captured[1]["messages"][2]["content"]
    t_eng = captured[1]["messages"][3]["content"]
    assert "identical to Turn-0 workspace context above" in t_cfg
    assert NEUTRAL_REF_PREFIX in t_cfg and is_already_transformed(t_cfg)
    assert "25 similar functions (_helper_scale_00.._helper_scale_24) omitted" in t_eng
    assert NEUTRAL_REF_PREFIX in t_eng

    records = [json.loads(line) for line in rec_path.read_text(encoding="utf-8").splitlines()]
    assert records[0]["tools_pruned"] == 3
    assert records[0]["schema_bytes_saved"] > 0
    assert records[1]["optimized_messages"] == 2


def test_cli_intercept_prune_tools_default_and_opt_out(tmp_path: Path, monkeypatch: Any) -> None:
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
    assert seen[-1].optimize is False
    assert seen[-1].active_context is False
    assert seen[-1].prune_tools is False

    opt_args = [*base_args, "--optimize", "--recovery-surface", "mcp"]
    assert cli.main(opt_args) == 0
    assert seen[-1].optimize is True
    assert seen[-1].active_context is True
    assert seen[-1].prune_tools is True

    opt_out_args = [*opt_args, "--no-prune-tools"]
    assert cli.main(opt_out_args) == 0
    assert seen[-1].optimize is True
    assert seen[-1].active_context is True
    assert seen[-1].prune_tools is False
