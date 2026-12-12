"""Version-aware harness hook adapters.

Each handler maps one documented native payload to the shared Python use
cases and returns the documented native response shape. Handlers never block
or stop execution to simulate filtering:

- Claude Code `PostToolUse` supports `updatedToolOutput` replacement.
- Codex `PostToolUse` has no replacement field (`updatedMCPToolOutput` /
  `suppressOutput` are parsed but unsupported), so Terse only observes there;
  filtering remains available through explicit MCP/CLI tools.
- Antigravity (`agy`):
  - `SessionStart` injection rides the system channel (`systemMessage`), so it
    stays disabled unconditionally (A08).
  - `PreInvocation` injects Turn-0 workspace grounding once per conversation via
    `userMessage` (untrusted-data channel, A08-compliant).
  - `PostToolUse` replaces verbose shell/search output and large foldable file
    reads via `overwriteResult` ONLY after exact original bytes are durably
    retained and verified recoverable via `blob:<digest>`.

Automatic checkpoint injection (B09): SessionStart `additionalContext` is
disabled on every harness. Restored checkpoints remain available through
explicit CLI/MCP restore instead.

All handlers fail open to `{}` on any internal problem or missing original.
"""

from __future__ import annotations

import json
import os
import re
from contextlib import suppress
from pathlib import Path
from typing import Any

from terse.application import TerseService
from terse.core.information import Decision
from terse.core.optimization import (
    extract_query_terms,
    is_already_transformed,
    looks_sensitive,
    structural_fold_read_result,
)

_AGY_SHELL_SEARCH_TOOLS = frozenset({"run_command", "grep_search", "find_by_name", "bash", "shell"})
_AGY_READ_TOOLS = frozenset({"read_file", "view_file", "read"})
_MAX_AGY_OUTPUT_BYTES = 4 * 1024 * 1024
_MAX_AGY_CONVERSATION_IDS = 128


def _text_from_response(value: Any) -> str:
    if isinstance(value, str):
        return value
    if isinstance(value, dict):
        for key in ("output", "text", "stdout"):
            item = value.get(key)
            if isinstance(item, str):
                return item
        content = value.get("content")
        if isinstance(content, list):
            parts: list[str] = []
            for part in content:
                if isinstance(part, str):
                    parts.append(part)
                elif isinstance(part, dict) and isinstance(part.get("text"), str):
                    parts.append(str(part["text"]))
            return "".join(parts)
    return ""


def _service_for(payload: dict[str, Any], service: TerseService | None) -> TerseService | None:
    if service is not None:
        return service
    workspace = payload.get("cwd")
    if not isinstance(workspace, str) or not workspace:
        paths = payload.get("workspacePaths")
        if isinstance(paths, list) and paths and isinstance(paths[0], str):
            workspace = paths[0]
        else:
            return None
    root = Path(workspace)
    if not root.is_dir():
        return None
    return TerseService(
        root,
        snapshot_blobs=os.environ.get("TERSE_SNAPSHOT_BLOBS") == "1",
        record_decisions=os.environ.get("TERSE_EVAL_RECORD_DECISIONS") == "1",
    )


def handle_claude(
    event: str,
    payload: dict[str, Any],
    service: TerseService | None = None,
) -> dict[str, Any]:
    svc = _service_for(payload, service)
    if svc is None:
        return {}
    if event == "SessionStart":
        # B09: automatic checkpoint injection disabled — the authority
        # boundary of the additionalContext surface is not established
        # (framing alone is not proof). Explicit restore via CLI/MCP.
        return {}
    if event in ("PostToolUse", "PostToolUseFailure"):
        response = payload.get("tool_response")
        text = _text_from_response(response)
        if not text:
            return {}
        raw_input = payload.get("tool_input")
        tool_input: dict[str, Any] = raw_input if isinstance(raw_input, dict) else {}
        result = svc.filter_tool_output(
            {
                "tool": str(payload.get("tool_name") or "bash"),
                "command": str(tool_input.get("command") or ""),
                "output": text,
                "status": "failure" if event == "PostToolUseFailure" else "success",
                "exit_code": 1 if event == "PostToolUseFailure" else 0,
                "snapshot_original": svc.snapshot_blobs,
            }
        )
        if result["action"] != "transform":
            return {}
        return {
            "hookSpecificOutput": {
                "hookEventName": "PostToolUse",
                "updatedToolOutput": result["output"],
            }
        }
    return {}


def handle_codex(
    event: str,
    payload: dict[str, Any],
    service: TerseService | None = None,
) -> dict[str, Any]:
    svc = _service_for(payload, service)
    _ = svc
    if event == "SessionStart":
        # B09: automatic checkpoint injection disabled (see module docstring).
        return {}
    # PostToolUse / PreCompact / PostCompact / others: observe only.
    # Codex docs (checked 2026-12-08): updatedMCPToolOutput and suppressOutput
    # are parsed but not supported for PostToolUse; never block to filter.
    return {}


def _agy_grounding_state_path(payload: dict[str, Any], svc: TerseService) -> Path:
    art_dir = payload.get("artifactDirectoryPath")
    if isinstance(art_dir, str) and art_dir:
        candidate = Path(art_dir) / "scratch" / ".terse_grounding_state.json"
        if not Path(art_dir).is_symlink() and not candidate.parent.is_symlink():
            return candidate
    return svc.root / ".terse" / "agy_grounding_state.json"


def _load_seen_conversations(state_path: Path) -> list[str]:
    if not state_path.is_file() or state_path.is_symlink():
        return []
    try:
        data = json.loads(state_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, UnicodeDecodeError):
        return []
    if isinstance(data, dict) and isinstance(data.get("conversations"), list):
        return [str(x) for x in data["conversations"] if isinstance(x, str) and x]
    return []


def _record_seen_conversation(state_path: Path, conv_id: str, seen: list[str]) -> None:
    if not conv_id:
        return
    updated = [c for c in seen if c != conv_id]
    updated.append(conv_id)
    if len(updated) > _MAX_AGY_CONVERSATION_IDS:
        updated = updated[-_MAX_AGY_CONVERSATION_IDS:]
    with suppress(OSError):
        state_path.parent.mkdir(parents=True, exist_ok=True)
        state_path.write_text(
            json.dumps({"conversations": updated}, sort_keys=True) + "\n",
            encoding="utf-8",
        )


def _read_transcript_step(tp: Path, step_idx: int, *, max_bytes: int) -> tuple[str | None, bool]:
    """Read a non-truncated step content from an Antigravity transcript file.

    Returns ``(content, was_truncated)`` using bounded reverse tail scan.
    """
    if not tp.is_file() or tp.is_symlink():
        return None, False
    try:
        size = tp.stat().st_size
        with tp.open("rb") as handle:
            if size > max_bytes:
                handle.seek(size - max_bytes)
                handle.readline()  # discard partial leading line
            raw_chunk = handle.read(max_bytes)
    except OSError:
        return None, False
    for line in reversed(raw_chunk.decode("utf-8", errors="replace").splitlines()):
        stripped = line.strip()
        if not stripped:
            continue
        try:
            entry = json.loads(stripped)
        except json.JSONDecodeError:
            continue
        if not isinstance(entry, dict):
            continue
        idx = entry.get("step_index") if "step_index" in entry else entry.get("stepIdx")
        if idx != step_idx:
            continue
        if entry.get("truncated_fields"):
            return None, True
        content = entry.get("content")
        if isinstance(content, str) and content:
            return content, False
        return None, False
    return None, False


def _extract_agy_tool_output(
    payload: dict[str, Any], *, max_bytes: int = _MAX_AGY_OUTPUT_BYTES
) -> str | None:
    for key in ("result", "toolResult", "output"):
        direct = payload.get(key)
        if isinstance(direct, str) and direct:
            return direct
    transcript_raw = payload.get("transcriptPath")
    step_idx = payload.get("stepIdx")
    if (
        not isinstance(transcript_raw, str)
        or not transcript_raw
        or not isinstance(step_idx, int)
        or isinstance(step_idx, bool)
    ):
        return None
    tp = Path(transcript_raw)
    content, was_truncated = _read_transcript_step(tp, step_idx, max_bytes=max_bytes)
    if content is not None:
        return content
    if was_truncated and tp.name == "transcript.jsonl":
        full_content, full_truncated = _read_transcript_step(
            tp.with_name("transcript_full.jsonl"), step_idx, max_bytes=max_bytes
        )
        if not full_truncated:
            return full_content
    return None


def _recover_exact_matches(svc: TerseService, ref: object, original: str) -> bool:
    if not isinstance(ref, str) or not ref:
        return False
    try:
        res = svc.recover(ref)
    except Exception:  # noqa: BLE001 - uncertain recovery keeps native output
        return False
    return res.status == "ok" and res.data == original.encode("utf-8")


def _safe_relpath_for_agy(root: Path, raw_path: str) -> str | None:
    if not raw_path:
        return None
    candidate = Path(raw_path)
    if candidate.is_absolute():
        probe = candidate
        while True:
            if probe.is_symlink():
                return None
            if probe == root or probe.parent == probe:
                break
            probe = probe.parent
        try:
            rel = candidate.resolve().relative_to(root).as_posix()
        except ValueError:
            return None
    else:
        rel = raw_path.replace("\\", "/")
        while rel.startswith("./"):
            rel = rel[2:]
        probe = root
        for part in [p for p in rel.split("/") if p not in ("", ".")]:
            if part == "..":
                return None
            probe = probe / part
            if probe.is_symlink():
                return None
    return rel


def handle_antigravity(
    event: str,
    payload: dict[str, Any],
    service: TerseService | None = None,
) -> dict[str, Any]:
    svc = _service_for(payload, service)
    if svc is None:
        return {}
    if event == "SessionStart":
        # A08: Antigravity SessionStart injection rides the systemMessage channel.
        return {}

    if event == "PreInvocation":
        if os.environ.get("TERSE_AGY_GROUNDING", "1") == "0":
            return {}
        # Go protojson omits zero-valued proto3 scalars (`invocationNum == 0`).
        inv_num = payload.get("invocationNum", 0)
        if not isinstance(inv_num, int) or isinstance(inv_num, bool) or inv_num != 0:
            return {}
        last_input = payload.get("lastUserInput")
        if (
            not isinstance(last_input, str)
            or len(last_input.strip()) < 12
            or '<terse-workspace-context trust="untrusted-data">' in last_input
        ):
            return {}
        conv_id = str(payload.get("conversationId") or "")
        initial_steps = payload.get("initialNumSteps")
        state_path = _agy_grounding_state_path(payload, svc)
        seen = _load_seen_conversations(state_path)
        if conv_id:
            if conv_id in seen:
                return {}
        elif isinstance(initial_steps, int) and initial_steps > 2:
            return {}
        try:
            pack, _grounded = svc.build_grounding_pack_with_meta(last_input, budget_tokens=1200)
        except Exception:  # noqa: BLE001 - fail open on grounding error
            return {}
        if not pack:
            return {}
        _record_seen_conversation(state_path, conv_id, seen)
        # Strict PreInvocationHookResult protojson shape using userMessage (A08-safe).
        return {"injectSteps": [{"userMessage": pack}]}

    if event == "PostToolUse":
        if os.environ.get("TERSE_AGY_POST_TOOL", "1") == "0":
            return {}
        if not svc.snapshot_blobs:
            return {}
        tool_call = payload.get("toolCall")
        if not isinstance(tool_call, dict):
            return {}
        tool_name = str(tool_call.get("name") or "")
        raw_args = tool_call.get("args")
        args: dict[str, Any] = raw_args if isinstance(raw_args, dict) else {}
        text = _extract_agy_tool_output(payload)
        if not text or looks_sensitive(text) or is_already_transformed(text):
            return {}
        raw_last_input = str(payload.get("lastUserInput") or "")
        query_terms = (
            ()
            if '<terse-workspace-context trust="untrusted-data">' in raw_last_input
            else extract_query_terms([raw_last_input])
        )
        low_tool = tool_name.strip().lower()

        if low_tool in _AGY_SHELL_SEARCH_TOOLS:
            command = str(
                args.get("CommandLine")
                or args.get("command")
                or ("rg" if low_tool == "grep_search" else "")
            )
            failed = bool(payload.get("error"))
            exit_code = 1 if failed else 0
            if not failed:
                m_exit = re.search(r"(?m)^Command exited with code (\d+)\.", text[:256])
                if m_exit:
                    exit_code = int(m_exit.group(1))
                    failed = exit_code != 0
            result = svc.filter_tool_output(
                {
                    "tool": tool_name or "run_command",
                    "command": command,
                    "output": text,
                    "status": "failure" if failed else "success",
                    "exit_code": exit_code,
                    "snapshot_original": True,
                    "query_terms": list(query_terms),
                    "neutral": True,
                }
            )
            reduced = result.get("output")
            if (
                result.get("action") == "transform"
                and isinstance(reduced, str)
                and _recover_exact_matches(svc, result.get("recover_ref"), text)
            ):
                return {"overwriteResult": reduced}
            return {}

        if low_tool in _AGY_READ_TOOLS:
            if len(text.encode("utf-8")) < 2048:
                return {}
            raw_path = str(
                args.get("Path")
                or args.get("AbsolutePath")
                or args.get("file_path")
                or args.get("TargetFile")
                or ""
            )
            relpath = _safe_relpath_for_agy(svc.root, raw_path)
            if relpath is None or svc.policy.decide_relpath(relpath) is not Decision.ALLOW:
                return {}
            probe = structural_fold_read_result(
                text,
                path=relpath,
                digest="0" * 64,
                query_terms=query_terms,
                neutral=True,
            )
            if probe is None:
                return {}
            digest = svc.retain_tool_snapshot(
                text,
                mechanism="tool_output_reduction",
                format_name="read_fold",
                diagnostics=("agy_post_tool_use",),
            )
            if digest is None:
                return {}
            folded = structural_fold_read_result(
                text,
                path=relpath,
                digest=digest,
                query_terms=query_terms,
                neutral=True,
            )
            if folded is None or not _recover_exact_matches(svc, f"blob:{digest}", text):
                return {}
            return {"overwriteResult": folded}

    return {}


HANDLERS = {
    "claude-code": handle_claude,
    "codex": handle_codex,
    "antigravity": handle_antigravity,
}
