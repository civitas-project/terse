"""Unit and integration tests for Terse Context Compiler V4 structural compression."""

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
from terse.core.interception import observable_execution_status
from terse.core.optimization import (
    NEUTRAL_REF_PREFIX,
    is_already_transformed,
    structural_fold_read_result,
)
from terse.core.protocols import (
    apply_active_patches,
    compact_tool_schemas,
    verify_active_request,
)
from terse.interceptor import InterceptorConfig, RequestInterceptor

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_v4", REPO / "benchmarks" / "eval_paired.py"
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


# -- 1. OmittedRef dedup & compact line-numbered grounding -------------------


def test_omitted_ref_dedup_and_compact_grounding_verbose_test_fix(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    task.build(tmp_path)
    svc = TerseService(tmp_path, snapshot_blobs=True)

    bundle = svc.build_context(query="calc_engine apply_fee total_settlement", budget_tokens=1200)
    omitted_keys = [(o.ref_id, o.relpath, o.reason) for o in bundle.omitted]
    assert len(omitted_keys) == len(set(omitted_keys))

    pack = svc.build_grounding_pack(task.prompt, budget_tokens=1200)
    assert pack is not None
    assert len(pack) < 2500
    assert "calc_engine.py" in pack
    assert "apply_fee" in pack
    assert pack.count("omitted (rank-limit)") <= 1


# -- 2. Structural / AST read folding ---------------------------------------


def test_structural_fold_read_result_preserves_code_and_folds_padding(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "multi-file-refactor")
    task.build(tmp_path)
    pricing_src = (tmp_path / "app" / "pricing.py").read_text(encoding="utf-8")
    wrapped = _wrap_opencode_read(pricing_src)

    folded = structural_fold_read_result(
        wrapped, path="app/pricing.py", digest="a" * 64, query_terms=("tier_discount_pct",)
    )
    assert folded is not None
    assert "00003| def discounted_unit_price" in folded
    assert "comment/blank lines omitted]" in folded
    assert "TODO: apply tier_discount_pct" in folded
    assert len(folded) <= int(len(wrapped) * 0.40)
    assert NEUTRAL_REF_PREFIX in folded and is_already_transformed(folded)


def test_structural_fold_read_result_folds_repetitive_test_functions(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    task.build(tmp_path)
    tests_src = (tmp_path / "tests" / "test_calc_engine.py").read_text(encoding="utf-8")
    wrapped = _wrap_opencode_read(tests_src)

    folded = structural_fold_read_result(
        wrapped,
        path="tests/test_calc_engine.py",
        digest="b" * 64,
        query_terms=("apply_fee", "total_settlement"),
    )
    assert folded is not None
    assert "180 similar functions" in folded
    assert "test_smoke_case_000" in folded and "test_smoke_case_179" in folded
    assert "def test_apply_fee_pct():" in folded
    assert "def test_total_settlement():" in folded
    assert len(folded) <= int(len(wrapped) * 0.20)
    assert NEUTRAL_REF_PREFIX in folded


def test_structural_fold_read_result_skips_short_nonfoldable_files() -> None:
    short = "def add(a: int, b: int) -> int:\n    return a + b\n"
    assert structural_fold_read_result(short, path="add.py", digest="c" * 64) is None


# -- 3. Structured test-runner status detection -----------------------------


def test_observable_execution_status_structured_footer() -> None:
    passing = (
        "\n".join(f"tests/test_m.py::test_{i:03d} PASSED" for i in range(40))
        + "\n=== 40 passed in 0.42s ===\n"
    )
    failing = (
        "\n".join(f"tests/test_m.py::test_{i:03d} PASSED" for i in range(40))
        + "\nFAILED tests/test_m.py::test_bad - AssertionError\n"
        + "=== 1 failed, 40 passed in 0.85s ===\n"
    )
    assert observable_execution_status(passing) is None
    assert (
        observable_execution_status(passing, command="ls -la", allow_structured_footer=True) is None
    )
    ok = observable_execution_status(
        passing, command="python3 -m pytest -q tests/test_m.py", allow_structured_footer=True
    )
    bad = observable_execution_status(failing, command="pytest -v", allow_structured_footer=True)
    assert ok is not None and ok.status == "success" and ok.exit_code == 0
    assert bad is not None and bad.status == "failure" and bad.exit_code == 1


# -- 4. Aggressive lossless tool schema compaction ---------------------------


def test_aggressive_schema_compaction_preserves_contracts() -> None:
    payload = {
        "model": "m",
        "tools": [
            {
                "type": "function",
                "function": {
                    "name": "read",
                    "description": (
                        "Read a file from the local filesystem. This tool reads UTF-8 source "
                        "files and returns line-numbered contents with optional offset and limit "
                        "parameters for inspecting code across modules cleanly."
                    ),
                    "parameters": {
                        "$schema": "http://json-schema.org/draft-07/schema#",
                        "type": "object",
                        "properties": {
                            "filePath": {
                                "type": "string",
                                "description": "The file path",
                                "examples": ["/workspace/app.py"],
                            },
                            "limit": {
                                "type": "integer",
                                "description": (
                                    "Maximum number of lines to read from "
                                    "the requested file offset."
                                ),
                            },
                        },
                        "required": ["filePath"],
                    },
                },
            }
        ],
        "messages": [{"role": "user", "content": "Inspect app.py."}],
    }
    comp_std, saved_std = compact_tool_schemas("chat_completions", payload, aggressive=False)
    comp_agg, saved_agg = compact_tool_schemas("chat_completions", payload, aggressive=True)
    assert comp_std is not None and comp_agg is not None
    assert saved_agg > saved_std
    # Tautological `filePath` desc and decorative `examples`/`$schema` were removed.
    props = comp_agg[0]["function"]["parameters"]["properties"]
    assert "description" not in props["filePath"]
    assert "examples" not in props["filePath"]
    assert "$schema" not in comp_agg[0]["function"]["parameters"]

    after = apply_active_patches(
        "chat_completions", payload, tool_patches={}, compacted_tools=comp_agg
    )
    assert verify_active_request(
        "chat_completions",
        payload,
        after,
        patched_tool_slots=frozenset(),
        tools_compacted=True,
    ).ok


# -- 5. End-to-end RequestInterceptor V4 active optimization -----------------


def test_interceptor_v4_at_emission_fold_and_passing_pytest(tmp_path: Path) -> None:
    task = next(t for t in ev.V2_EFFICIENCY_TASKS if t.task_id == "verbose-test-fix")
    task.build(tmp_path)
    raw_test_file = _wrap_opencode_read(
        (tmp_path / "tests" / "test_calc_engine.py").read_text(encoding="utf-8")
    )
    passing_pytest = (
        "============================= test session starts ==============================\n"
        + "\n".join(f"tests/test_calc_engine.py::test_case_{i:03d} PASSED" for i in range(60))
        + "\n========================= 60 passed in 0.45s ========================\n"
    )
    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": f"r-{len(captured)}",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 500, "completion_tokens": 10, "total_tokens": 510},
            },
        )

    rec_path = tmp_path / "v4.jsonl"
    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        grounding_budget_tokens=1200,
        epoch_watermark_tokens=8000,
        recovery_surface="mcp",
        record_path=rec_path,
        record_decisions=True,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()

    turn1 = {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "System"},
            {"role": "user", "content": task.prompt},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_read",
                        "type": "function",
                        "function": {
                            "name": "read",
                            "arguments": '{"filePath":"tests/test_calc_engine.py"}',
                        },
                    },
                    {
                        "id": "call_pytest",
                        "type": "function",
                        "function": {
                            "name": "bash",
                            "arguments": json.dumps(
                                {"command": "python3 -m pytest -v tests/test_calc_engine.py"}
                            ),
                        },
                    },
                ],
            },
            {"role": "tool", "tool_call_id": "call_read", "content": raw_test_file},
            {"role": "tool", "tool_call_id": "call_pytest", "content": passing_pytest},
        ],
    }

    async def send_turns() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            r1 = await client.post("/v1/chat/completions", json=turn1)
            assert r1.status_code == 200
            turn2 = {
                **turn1,
                "messages": [
                    *turn1["messages"],
                    {"role": "assistant", "content": "checking"},
                    {"role": "user", "content": "continue"},
                ],
            }
            r2 = await client.post("/v1/chat/completions", json=turn2)
            assert r2.status_code == 200

    _run(send_turns())
    assert len(captured) == 2
    t_read = captured[0]["messages"][3]["content"]
    t_pytest = captured[0]["messages"][4]["content"]
    assert "180 similar functions" in t_read
    assert NEUTRAL_REF_PREFIX in t_read
    assert "60 passed" in t_pytest
    assert NEUTRAL_REF_PREFIX in t_pytest
    assert len(t_pytest) < len(passing_pytest) // 2
    # Turn 2 reuses byte-identical prefix!
    assert captured[0]["messages"][:5] == captured[1]["messages"][:5]


# -- 6. Pre-qualification grounding stems, bypass recording & expect_bypass --


def test_compile_context_singular_stems_verify_pricing_delivery(tmp_path: Path) -> None:
    from terse.core.optimization import extract_grounding_query

    task = next(t for t in ev.TASKS if t.task_id == "compile-context")
    task.build(tmp_path)
    query = extract_grounding_query(task.prompt)
    assert "discount" in query and "calculate" in query

    svc = TerseService(tmp_path, snapshot_blobs=True, record_decisions=True)
    pack = svc.build_grounding_pack(task.prompt, budget_tokens=1200)
    assert pack is not None and "pkg/pricing.py" in pack
    evidence = dict(
        ev._optimization_evidence("terse", "", tmp_path, tool_calls=0, task=task, run_id="r1")
    )
    assert evidence["context_compilation"] == "verified"
    assert evidence["context_delivery"] == "verified"


def test_repair_bug_and_implement_multi_verify_context_compilation(tmp_path: Path) -> None:
    for task_id in ("repair-bug", "implement-multi"):
        ws = tmp_path / task_id
        ws.mkdir()
        task = next(t for t in ev.TASKS if t.task_id == task_id)
        task.build(ws)
        svc = TerseService(ws, snapshot_blobs=True, record_decisions=True)
        pack = svc.build_grounding_pack(task.prompt, budget_tokens=1200)
        assert pack is not None
        evidence = dict(
            ev._optimization_evidence("terse", "", ws, tool_calls=0, task=task, run_id="r1")
        )
        assert evidence["context_compilation"] == "verified"
        assert evidence["context_delivery"] == "verified"


def test_interceptor_records_pass_decision_once_per_small_slot(tmp_path: Path) -> None:
    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": f"r-{len(captured)}",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "done"}}],
                "usage": {"prompt_tokens": 100, "completion_tokens": 10, "total_tokens": 110},
            },
        )

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        record_decisions=True,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()
    turn1 = {
        "model": "test-model",
        "messages": [
            {"role": "system", "content": "System"},
            {"role": "user", "content": "Find calculate_discount."},
            {
                "role": "assistant",
                "content": None,
                "tool_calls": [
                    {
                        "id": "call_small",
                        "type": "function",
                        "function": {"name": "read", "arguments": '{"filePath":"pkg/pricing.py"}'},
                    }
                ],
            },
            {"role": "tool", "tool_call_id": "call_small", "content": "def f():\n    return 1\n"},
        ],
    }

    async def send_turns() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            assert (await client.post("/v1/chat/completions", json=turn1)).status_code == 200
            turn2 = {
                **turn1,
                "messages": [
                    *turn1["messages"],
                    {"role": "assistant", "content": "next"},
                    {"role": "user", "content": "confirm"},
                ],
            }
            assert (await client.post("/v1/chat/completions", json=turn2)).status_code == 200

    _run(send_turns())
    evidence = dict(ev._optimization_evidence("terse", "", tmp_path, tool_calls=1))
    assert evidence["tool_output_reduction"] == "bypass_intentional"
    from terse.storage import WorkspaceStore

    passes = [
        e
        for e in WorkspaceStore(tmp_path).list_usage_events(kind="optimization")
        if e.get("mechanism") == "tool_output_reduction" and e.get("action") == "pass"
    ]
    assert len(passes) == 1
    assert passes[0]["diagnostics"] == ["small output bypass"]


def test_optimization_predicate_expect_bypass_zero_tool_calls() -> None:
    from tests.test_residual_d05 import all_records, predicate, record

    # When grounding_pack solved the task with 0 tool calls on explore-components, accept it.
    zero_call = [
        record(
            "explore-components",
            "terse",
            trial,
            evidence=(("grounding_pack", "verified"),),
        )
        for trial in range(2)
    ]
    zero_call_full = [
        r for r in all_records(2) if not (r.arm == "terse" and r.task_id == "explore-components")
    ]
    for r in zero_call:
        r.tool_calls = 0
    zero_call_full.extend(zero_call)
    assert predicate(zero_call_full) == "ok"

    # When tool_calls >= 1 without bypass_intentional, still reject/unknown.
    nonzero_missing_bypass = [
        r for r in all_records(2) if not (r.arm == "terse" and r.task_id == "explore-components")
    ]
    for trial in range(2):
        bad = record(
            "explore-components", "terse", trial, evidence=(("grounding_pack", "verified"),)
        )
        bad.tool_calls = 1
        nonzero_missing_bypass.append(bad)
    assert predicate(nonzero_missing_bypass) == "unknown"


def test_token_semantics_stop_matches_sample_wide_policy() -> None:
    import dataclasses

    from tests.test_residual_e01_e04 import PILOT, record

    full_cfg = dataclasses.replace(ev.load_pilot_config(PILOT), scope="full")
    verified_run = record(ev.TASKS[0].task_id, "native", token_semantics_verified=True)
    single_turn_none = record(ev.TASKS[0].task_id, "terse", token_semantics_verified=None)
    contradicted = record(ev.TASKS[0].task_id, "terse", token_semantics_verified=False)

    assert ev._rule_stop_reason([single_turn_none], full_cfg) == "token semantics unverified"
    assert ev._rule_stop_reason([verified_run, single_turn_none], full_cfg) == ""
    assert ev._rule_stop_reason([verified_run, contradicted], full_cfg) == (
        "token semantics contradicted"
    )
    assert ev._rule_stop_reason([single_turn_none], full_cfg, check_unexercised=False) == ""
    assert ev._rule_stop_reason([contradicted], full_cfg, check_unexercised=False) == (
        "token semantics contradicted"
    )


def test_cli_intercept_active_context_default_and_opt_out(tmp_path: Path, monkeypatch: Any) -> None:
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
    assert seen[-1].optimize is False and seen[-1].active_context is False

    opt_args = [*base_args, "--optimize", "--recovery-surface", "mcp"]
    assert cli.main(opt_args) == 0
    assert seen[-1].optimize is True and seen[-1].active_context is True

    opt_out_args = [*opt_args, "--no-active-context"]
    assert cli.main(opt_out_args) == 0
    assert seen[-1].optimize is True and seen[-1].active_context is False
