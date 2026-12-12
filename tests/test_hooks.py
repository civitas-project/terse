"""Cross-harness hook adapters against documented payload shapes (ARCH §9)."""

import time

from terse.application import TerseService
from terse.core.lifecycle import Checkpoint
from terse.hooks import handle_antigravity, handle_claude, handle_codex

PYTEST_BIG = (
    "tests/test_pad.py .....\n" * 40
    + """tests/test_a.py F
FAILED tests/test_a.py::test_alloc - assert 112 == 128
E       assert 112 == 128
========================= 1 failed, 3 passed in 0.42s =========================
"""
)


def make_service(tmp_path, *, snapshot: bool = True):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(n):\n    return n\n")
    svc = TerseService(ws, snapshot_blobs=snapshot)
    svc.index()
    return svc


def save_checkpoint(svc: TerseService) -> None:
    svc.save_checkpoint(
        Checkpoint(
            task_id="t",
            seq=0,
            objective="fix allocate",
            next_step="run tests",
            created_at=time.time(),
        )
    )


def test_claude_post_tool_use_replaces_with_updated_tool_output(tmp_path) -> None:
    svc = make_service(tmp_path)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "uv run pytest -q"},
        "tool_response": PYTEST_BIG,
        "cwd": str(svc.root),
    }
    result = handle_claude("PostToolUse", payload, svc)
    replaced = result["hookSpecificOutput"]["updatedToolOutput"]
    assert result["hookSpecificOutput"]["hookEventName"] == "PostToolUse"
    assert "test_alloc" in replaced
    assert "1 failed" in replaced
    assert replaced.startswith("terse-filtered:")


def test_claude_without_snapshot_passes_native(tmp_path) -> None:
    svc = make_service(tmp_path, snapshot=False)
    payload = {
        "tool_name": "Bash",
        "tool_input": {},
        "tool_response": PYTEST_BIG,
        "cwd": str(svc.root),
    }
    assert handle_claude("PostToolUse", payload, svc) == {}


def test_claude_session_start_adds_checkpoint(tmp_path) -> None:
    # B09: automatic checkpoint injection disabled — the additionalContext
    # authority boundary is not established by framing alone.
    svc = make_service(tmp_path)
    assert handle_claude("SessionStart", {"cwd": str(svc.root)}, svc) == {}
    save_checkpoint(svc)
    assert handle_claude("SessionStart", {"cwd": str(svc.root)}, svc) == {}


def test_codex_post_tool_use_observe_only_never_replace_or_block(tmp_path) -> None:
    svc = make_service(tmp_path)
    payload = {
        "tool_name": "Bash",
        "tool_input": {"command": "uv run pytest -q"},
        "tool_response": PYTEST_BIG,
        "cwd": str(svc.root),
        "hook_event_name": "PostToolUse",
    }
    result = handle_codex("PostToolUse", payload, svc)
    assert result == {}
    flat = str(result)
    assert "updatedMCPToolOutput" not in flat
    assert "suppressOutput" not in flat
    assert "block" not in flat


def test_codex_session_start_additional_context(tmp_path) -> None:
    # B09: automatic checkpoint injection disabled (see Claude test above).
    svc = make_service(tmp_path)
    save_checkpoint(svc)
    payload = {"source": "compact", "cwd": str(svc.root), "hook_event_name": "SessionStart"}
    assert handle_codex("SessionStart", payload, svc) == {}


def test_antigravity_observe_only_no_system_injection(tmp_path) -> None:
    # A08: Antigravity's only injection surface is a system channel, so
    # restored checkpoint data is never injected there.
    svc = make_service(tmp_path)
    save_checkpoint(svc)
    payload = {
        "cwd": str(svc.root),
        "hookEventName": "SessionStart",
        "workspacePaths": [str(svc.root)],
    }
    result = handle_antigravity("SessionStart", payload, svc)
    assert result == {}
    post = handle_antigravity(
        "PostToolUse", {"cwd": str(svc.root), "toolCall": {"name": "run_command"}}, svc
    )
    assert post == {}


def test_malformed_payloads_yield_empty_native_response(tmp_path) -> None:
    svc = make_service(tmp_path)
    for handler, event in (
        (handle_claude, "PostToolUse"),
        (handle_codex, "PostToolUse"),
        (handle_antigravity, "PostToolUse"),
    ):
        assert handler(event, {}, svc) == {}
        assert handler(event, {"cwd": "/nonexistent-terse-ws"}, None) == {}
