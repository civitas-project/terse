"""Terse CLI: thin presentation over shared application use cases.

Machine output (`--json`) uses a stable envelope:
``{"version": 1, "status": ..., ...}``. Exit codes: 0 ok/partial,
2 stale/expired/unavailable/blocked, 3 denied/not-found/conflict,
4 internal or corrupt-store error.
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
import time
from pathlib import Path
from typing import Any

from terse import __version__
from terse.application import DeniedError, TerseError, TerseService
from terse.core.context import Fidelity, render_text
from terse.core.lifecycle import Checkpoint
from terse.installer import InstallConflictError
from terse.storage import CorruptStoreError

LOG = logging.getLogger(__name__)
MAX_STDIN_BYTES = 16 * 1024 * 1024
EXIT_CODES = {"ok": 0, "stale": 2, "expired": 2, "unavailable": 2, "denied": 3, "not_found": 3}


def _service(workspace: Path) -> TerseService:
    return TerseService(
        workspace.resolve(),
        snapshot_blobs=os.environ.get("TERSE_SNAPSHOT_BLOBS") == "1",
        record_decisions=os.environ.get("TERSE_EVAL_RECORD_DECISIONS") == "1",
    )


def _emit(payload: dict[str, Any], *, as_json: bool, text: str | None = None) -> None:
    if as_json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    elif text is not None:
        sys.stdout.write(text if text.endswith("\n") else text + "\n")
    else:
        print(json.dumps(payload, sort_keys=True))


def _add_workspace(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--workspace", default=".", help="authorized workspace root")


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(prog="terse", description="Terse context efficiency layer")
    parser.add_argument("--version", action="version", version=f"terse {__version__}")
    sub = parser.add_subparsers(
        dest="command",
        required=True,
        metavar=(
            "{context,recover,index,status,doctor,install,uninstall,setup,stats,"
            "purge,checkpoint,handoff,mcp,intercept}"
        ),
    )

    p = sub.add_parser("context", help="build a versioned context bundle")
    _add_workspace(p)
    p.add_argument("--query", default="")
    p.add_argument("--anchor", action="append", default=[])
    p.add_argument("--fidelity", default="auto", choices=[f.value for f in Fidelity])
    p.add_argument("--budget", type=int, default=None)
    p.add_argument("--high-risk", action="store_true")
    p.add_argument("--expand-hops", type=int, default=2)
    p.add_argument("--max-candidates", type=int, default=64)
    p.add_argument(
        "--adaptive-rendering",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "render homogeneous typed rows adaptively in text output "
            "(default: False; the versioned JSON envelope is unchanged)"
        ),
    )
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("recover", help="recover exact bytes for a ref")
    _add_workspace(p)
    p.add_argument("--ref", required=True)
    p.add_argument(
        "--fidelity", default="exact", choices=["exact"], help="recovery is always exact bytes"
    )
    p.add_argument("--version", default=None)
    p.add_argument("--start", type=int, default=None)
    p.add_argument("--end", type=int, default=None)
    p.add_argument("--line-start", type=int, default=None)
    p.add_argument("--line-end", type=int, default=None)
    p.add_argument("--pattern", default=None)
    p.add_argument("--context-lines", type=int, default=2)
    p.add_argument("--max-bytes", type=int, default=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("index", help="refresh the workspace index")
    _add_workspace(p)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("status", help="workspace/store status")
    _add_workspace(p)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("doctor", help="probe harness runtimes, capabilities, and workspace health")
    p.add_argument(
        "--harness",
        default="all",
        choices=["all", "opencode", "claude-code", "codex", "antigravity", "agy"],
    )
    _add_workspace(p)
    p.add_argument("--json", action="store_true")

    for name in ("install", "uninstall"):
        p = sub.add_parser(name, help=f"{name} Terse integration (project scope)")
        p.add_argument(
            "--harness",
            required=True,
            choices=["opencode", "claude-code", "codex", "antigravity", "agy"],
        )
        _add_workspace(p)
        p.add_argument("--scope", default="project", choices=["project"])
        if name == "install":
            p.add_argument(
                "--with-mcp",
                action="store_true",
                help="also configure project-scoped MCP server entry (opencode)",
            )
        p.add_argument("--dry-run", action="store_true")
        p.add_argument("--force", action="store_true")
        p.add_argument("--json", action="store_true")

    p = sub.add_parser(
        "setup", help="one-step workspace setup for detected harnesses (OpenCode / Antigravity)"
    )
    _add_workspace(p)
    p.add_argument(
        "--harness",
        default="auto",
        choices=["auto", "all", "opencode", "claude-code", "codex", "antigravity", "agy"],
    )
    p.add_argument("--dry-run", action="store_true")
    p.add_argument("--force", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("stats", help="summarize interceptor token/byte efficiency records")
    _add_workspace(p)
    p.add_argument(
        "--record",
        default=None,
        help="path to interceptor JSONL log (default: <workspace>/.terse/intercept.jsonl)",
    )
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("purge", help="purge expired Terse state (or all own state with --all)")
    _add_workspace(p)
    p.add_argument("--all", action="store_true")
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("checkpoint", help="save or restore a scoped checkpoint")
    cp_sub = p.add_subparsers(dest="checkpoint_command", required=True)
    s = cp_sub.add_parser("save")
    _add_workspace(s)
    s.add_argument("--task-id", required=True)
    s.add_argument("--objective", required=True)
    s.add_argument("--constraint", action="append", default=[])
    s.add_argument("--decision", action="append", default=[])
    s.add_argument("--pending", action="append", default=[])
    s.add_argument("--failure", action="append", default=[])
    s.add_argument("--next-step", default="")
    s.add_argument("--changed-ref", action="append", default=[], help="REF=DIGEST (repeatable)")
    s.add_argument("--json", action="store_true")
    r = cp_sub.add_parser("restore")
    _add_workspace(r)
    r.add_argument("--task-id", default=None)
    r.add_argument("--json", action="store_true")

    p = sub.add_parser("handoff", help="build a scoped evidence handoff")
    _add_workspace(p)
    p.add_argument("--objective", required=True)
    p.add_argument("--recipient", default=".")
    p.add_argument("--query", default="")
    p.add_argument("--anchor", action="append", default=[])
    p.add_argument("--budget", type=int, default=None)
    p.add_argument("--json", action="store_true")

    p = sub.add_parser("mcp", help="run the MCP stdio server for a workspace")
    _add_workspace(p)
    p.add_argument("--eval-run-id", default=None, help=argparse.SUPPRESS)

    p = sub.add_parser(
        "intercept", help="run the optional local OpenAI-compatible request interceptor"
    )
    _add_workspace(p)
    p.add_argument(
        "--upstream",
        required=True,
        help="authorized upstream chat-completions URL (the only forwarding target)",
    )
    p.add_argument("--host", default="127.0.0.1", help="local loopback bind address")
    p.add_argument("--port", type=int, default=8765)
    p.add_argument(
        "--profile",
        choices=["observe", "balanced", "max"],
        default=None,
        help=(
            "ergonomic preset: observe (read-only), balanced (active context, tool pruning, "
            "epoch compaction & MCP recovery), or max (balanced + schema compaction, "
            "cache breakpoints & --trim-system-prompt)"
        ),
    )
    p.add_argument(
        "--optimize",
        action="store_true",
        help="enable the existing tool-output reduction (requires recovery in --workspace)",
    )
    p.add_argument(
        "--recovery-surface",
        choices=["mcp", "cli"],
        default=None,
        help="authorized agent recovery surface in the same workspace (required with --optimize)",
    )
    p.add_argument(
        "--record",
        default=None,
        help="append capability-aware measurement records (JSONL, no content or credentials)",
    )
    p.add_argument(
        "--record-decisions",
        action="store_true",
        help=(
            "record optimization decisions in the workspace store for evidence "
            "(no content or credentials)"
        ),
    )
    p.add_argument("--timeout", type=float, default=60.0, help="upstream timeout seconds")
    p.add_argument(
        "--stream-idle-timeout",
        type=float,
        default=None,
        help="streaming inactivity timeout seconds (default 300)",
    )
    p.add_argument(
        "--protocol",
        choices=["auto", "chat_completions", "responses", "anthropic_messages"],
        default="auto",
        help="API protocol served at the interception boundary (default: infer from upstream URL)",
    )
    p.add_argument(
        "--epoch-watermark-tokens",
        type=int,
        default=None,
        help=(
            "minimum deferred token savings before retroactive epoch compaction triggers "
            "(default: 1800 with active context, 6000 otherwise)"
        ),
    )
    p.add_argument(
        "--active-context",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "enable Active Context Layer (default: enabled automatically when --optimize is "
            "passed; pass --no-active-context for passive tool-output filtering only)"
        ),
    )
    p.add_argument(
        "--adaptive-rendering",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "render eligible structured tool output adaptively (compact JSON) instead of "
            "passing it through (default: False; legacy rendering is always the fallback)"
        ),
    )
    p.add_argument(
        "--grounding-budget-tokens",
        type=int,
        default=1200,
        help="token budget for Turn-0 workspace grounding pack when --active-context is set",
    )
    p.add_argument(
        "--prune-tools",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "deterministically prune unused non-coding tools (web/question/subagent/skill/todo) "
            "from tools[] on Turn 0 unless hinted in prompt or called (default: enabled on "
            "--optimize; pass --no-prune-tools to disable)"
        ),
    )
    p.add_argument(
        "--trim-system-prompt",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "opt-in system trimming: remove unused Code Mode / Skills doc blocks from the harness "
            "system prompt only for tools already pruned in tools[] (default: False; preserves A08)"
        ),
    )
    p.add_argument(
        "--protocol-caching",
        action=argparse.BooleanOptionalAction,
        default=None,
        help=(
            "inject lossless ephemeral cache_control breakpoints on Anthropic /v1/messages "
            "(default: enabled on anthropic_messages with active context)"
        ),
    )
    p.add_argument(
        "--stateful-responses",
        action=argparse.BooleanOptionalAction,
        default=False,
        help=(
            "opt-in stateful /v1/responses continuation via previous_response_id + delta input "
            "(default: False)"
        ),
    )
    p.add_argument("--max-request-bytes", type=int, default=None)
    p.add_argument("--max-response-bytes", type=int, default=None)

    # internal bridge transports (not listed in --help)
    p = sub.add_parser("filter-output")
    _add_workspace(p)
    p = sub.add_parser("checkpoint-text")
    _add_workspace(p)
    p = sub.add_parser("worker")
    _add_workspace(p)
    p.add_argument("--idle-timeout-seconds", type=float, default=None, help=argparse.SUPPRESS)
    p = sub.add_parser("hook")
    p.add_argument(
        "--harness", required=True, choices=["claude-code", "codex", "antigravity", "agy"]
    )
    p.add_argument("--event", required=True)
    _add_workspace(p)
    return parser


def _cmd_context(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    bundle = svc.build_context(
        query=args.query,
        anchors=tuple(args.anchor),
        fidelity=Fidelity(args.fidelity),
        budget_tokens=args.budget,
        high_risk=args.high_risk,
        expand_hops=args.expand_hops,
        max_candidates=args.max_candidates,
    )
    payload = {"version": 1, "status": bundle.sufficiency.value, "bundle": bundle.to_dict()}
    _emit(payload, as_json=args.json, text=render_text(bundle, adaptive=args.adaptive_rendering))
    if bundle.sufficiency.value in ("blocked", "unknown"):
        return 2
    return 0


def _cmd_recover(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    result = svc.recover(
        args.ref,
        expected_version=args.version,
        start=args.start,
        end=args.end,
        line_start=args.line_start,
        line_end=args.line_end,
        pattern=args.pattern,
        context_lines=args.context_lines,
        max_bytes=args.max_bytes,
    )
    payload = {"version": 1, **result.to_dict()}
    if args.json:
        _emit(payload, as_json=True)
    elif result.status == "ok":
        if result.text is not None:
            sys.stdout.write(result.text)
        else:
            sys.stdout.write(payload["content_b64"] or "")
    else:
        print(f"recover: {result.status} ref={result.ref_id}", file=sys.stderr)
        for diag in result.diagnostics:
            print(f"  {diag}", file=sys.stderr)
    return EXIT_CODES.get(result.status, 4)


def _cmd_index(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    report = svc.index()
    payload = {
        "version": 1,
        "status": "ok",
        "generation": report.generation,
        "files": report.files,
        "parsed": report.parsed,
        "reused": report.reused,
        "removed": report.removed,
        "skipped": [{"relpath": s.relpath, "reason": s.reason} for s in report.skipped],
        "diagnostics": list(report.diagnostics),
    }
    text = (
        f"index generation={report.generation} files={report.files} "
        f"parsed={report.parsed} reused={report.reused} removed={report.removed}\n"
    )
    _emit(payload, as_json=args.json, text=text)
    return 0


def _cmd_status(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    payload = {"version": 1, **svc.status()}
    text = (
        f"workspace={payload['workspace_id']} generation={payload['generation']} "
        f"sources={payload['sources']} symbols={payload['symbols']} store={payload['store']}\n"
    )
    _emit(payload, as_json=args.json, text=text)
    return 0 if payload["store"] == "ok" else 4


def _format_doctor_text(info: dict[str, Any]) -> str:
    lines = [
        f"harness={info['harness']} binary={info['binary']} version={info['version']} "
        f"state={info['state']}"
    ]
    for c in info["capabilities"]:
        lines.append(f"  capability {c['operation']} surface={c['surface']} state={c['state']}")
    check = info.get("workspace_check")
    if isinstance(check, dict):
        raw_store_ok = check.get("store_ok")
        store_state = "ok" if raw_store_ok else ("error" if raw_store_ok is False else "unindexed")
        line = (
            f"  workspace={check['workspace']} installed={check['installed']} "
            f"mcp={check['mcp_configured']} store={store_state} "
            f"sources={check['sources']} symbols={check['symbols']}"
        )
        if "plugin_valid" in check:
            line += f" plugin_valid={check['plugin_valid']}"
        lines.append(line)
        for finding in check.get("plugin_findings", []):
            lines.append(f"  finding: {finding}")
        for step in check.get("next_steps", []):
            lines.append(f"  next: {step}")
    return "\n".join(lines) + "\n"


def _cmd_doctor(args: argparse.Namespace) -> int:
    from terse.installer import probe_harness

    ws = Path(args.workspace) if getattr(args, "workspace", None) else None
    if args.harness == "all":
        infos = [probe_harness(h, workspace=ws) for h in ("opencode", "antigravity")]
        payload: dict[str, Any] = {"version": 1, "harnesses": infos}
        text = "".join(_format_doctor_text(info) for info in infos)
        _emit(payload, as_json=args.json, text=text)
        return 0
    info = probe_harness(args.harness, workspace=ws)
    payload = {"version": 1, **info}
    _emit(payload, as_json=args.json, text=_format_doctor_text(info))
    return 0


def _cmd_install(args: argparse.Namespace, *, uninstall: bool) -> int:
    from terse.installer import install_harness, uninstall_harness

    workspace = Path(args.workspace)
    if uninstall:
        result = uninstall_harness(workspace, args.harness, dry_run=args.dry_run)
    else:
        result = install_harness(
            workspace,
            args.harness,
            dry_run=args.dry_run,
            force=args.force,
            with_mcp=bool(getattr(args, "with_mcp", False)),
        )
    payload = {"version": 1, **result.to_dict()}
    text = (
        f"{result.action} harness={result.harness} dry_run={result.dry_run} "
        f"changed={result.changed} conflicts={result.conflicts}\n"
    )
    _emit(payload, as_json=args.json, text=text)
    return 3 if result.conflicts else 0


def _cmd_setup(args: argparse.Namespace) -> int:
    from terse.installer import install_harness, normalize_harness, probe_harness

    ws = Path(args.workspace).resolve()
    if args.harness == "all":
        targets = ["opencode", "antigravity"]
    elif args.harness == "auto":
        available = [
            h for h in ("opencode", "antigravity") if probe_harness(h).get("state") == "available"
        ]
        targets = available or ["opencode", "antigravity"]
    else:
        targets = [normalize_harness(args.harness)]

    results = [
        install_harness(
            ws,
            h,
            dry_run=args.dry_run,
            force=args.force,
            with_mcp=(h == "opencode"),
        )
        for h in targets
    ]
    has_conflict = any(r.conflicts for r in results)
    index_payload: dict[str, Any] | None = None
    if not args.dry_run and not has_conflict:
        rep = _service(ws).index()
        index_payload = {
            "generation": rep.generation,
            "files": rep.files,
            "parsed": rep.parsed,
            "reused": rep.reused,
            "removed": rep.removed,
        }
    doctor_infos = [probe_harness(h, workspace=ws) for h in targets] if not args.dry_run else []
    payload: dict[str, Any] = {
        "version": 1,
        "status": "conflict" if has_conflict else "ok",
        "workspace": str(ws),
        "dry_run": bool(args.dry_run),
        "harnesses": targets,
        "results": [r.to_dict() for r in results],
        "index": index_payload,
        "doctor": doctor_infos,
    }
    lines: list[str] = []
    for r in results:
        lines.append(f"{r.action} harness={r.harness} changed={r.changed} conflicts={r.conflicts}")
    if index_payload is not None:
        lines.append(
            f"index generation={index_payload['generation']} files={index_payload['files']} "
            f"parsed={index_payload['parsed']} reused={index_payload['reused']}"
        )
    for info in doctor_infos:
        chk = info.get("workspace_check", {})
        if info["harness"] == "antigravity":
            lines.append(
                f"ready: agy plugin={chk.get('installed')} mcp={chk.get('mcp_configured')} "
                f"plugin_valid={chk.get('plugin_valid')}"
            )
        elif info["harness"] == "opencode":
            lines.append(
                f"ready: opencode bridge={chk.get('installed')} mcp={chk.get('mcp_configured')}"
            )
            lines.append(
                f"  next: terse intercept --workspace {ws} --upstream <UPSTREAM_URL> "
                "--profile balanced"
            )
    _emit(payload, as_json=args.json, text="\n".join(lines) + "\n")
    return 3 if has_conflict else 0


def _as_int(value: object) -> int:
    """Tolerant numeric field from an arbitrary JSONL record (0 when unusable)."""
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, (int, float, str)):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 0
    return 0


def _percentile(sorted_vals: list[int], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return float(sorted_vals[0])
    pos = (len(sorted_vals) - 1) * pct
    lo = int(pos)
    hi = min(len(sorted_vals) - 1, lo + 1)
    frac = pos - lo
    return sorted_vals[lo] * (1.0 - frac) + sorted_vals[hi] * frac


def _cmd_stats(args: argparse.Namespace) -> int:
    ws = Path(args.workspace).resolve()
    record_path = Path(args.record) if args.record else (ws / ".terse" / "intercept.jsonl")
    if not record_path.is_file():
        payload: dict[str, Any] = {
            "version": 1,
            "status": "empty",
            "record_path": str(record_path),
            "requests": 0,
        }
        _emit(
            payload,
            as_json=args.json,
            text=(
                f"stats: no measurement records at {record_path} "
                "(pass --record .terse/intercept.jsonl to terse intercept)\n"
            ),
        )
        return 0

    records: list[dict[str, Any]] = []
    for raw in record_path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            item = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(item, dict):
            records.append(item)

    if not records:
        payload = {
            "version": 1,
            "status": "empty",
            "record_path": str(record_path),
            "requests": 0,
        }
        _emit(payload, as_json=args.json, text=f"stats: 0 valid records in {record_path}\n")
        return 0

    req_bytes = sum(_as_int(r.get("request_bytes")) for r in records)
    orig_bytes = sum(
        _as_int(r.get("original_request_bytes"))
        if r.get("original_request_bytes") is not None
        else _as_int(r.get("request_bytes"))
        for r in records
    )
    bytes_saved = orig_bytes - req_bytes
    bytes_saved_pct = round((bytes_saved / orig_bytes) * 100.0, 2) if orig_bytes > 0 else 0.0
    opt_msgs = sum(_as_int(r.get("optimized_messages")) for r in records)
    byp_msgs = sum(_as_int(r.get("bypassed_messages")) for r in records)
    schema_saved = sum(_as_int(r.get("schema_bytes_saved")) for r in records)
    sys_saved = sum(_as_int(r.get("system_bytes_saved")) for r in records)
    tools_pruned = sum(_as_int(r.get("tools_pruned")) for r in records)
    epochs = sum(1 for r in records if r.get("epoch_triggered"))
    groundings = sum(1 for r in records if r.get("grounding_injected"))
    opt_reqs = sum(
        1
        for r in records
        if (r.get("optimized_messages") or 0) > 0
        or (r.get("schema_bytes_saved") or 0) > 0
        or (r.get("system_bytes_saved") or 0) > 0
        or r.get("grounding_injected")
        or (r.get("tools_pruned") or 0) > 0
        or r.get("stateful_delta_used")
    )

    in_tok = 0
    cached_tok = 0
    out_tok = 0
    total_tok = 0
    usage_reqs = 0
    for r in records:
        pu = r.get("provider_usage")
        if isinstance(pu, dict):
            usage_reqs += 1
            in_tok += _as_int(pu.get("input_tokens"))
            cached_tok += _as_int(pu.get("cached_input_tokens"))
            out_tok += _as_int(pu.get("output_tokens"))
            total_tok += _as_int(pu.get("total_tokens"))
    cache_hit_ratio = round((cached_tok / in_tok) * 100.0, 2) if in_tok > 0 else None

    latencies = sorted(
        int(r["optimization_ms"]) for r in records if isinstance(r.get("optimization_ms"), int)
    )
    med_ms = round(_percentile(latencies, 0.5), 1)
    p95_ms = round(_percentile(latencies, 0.95), 1)

    payload = {
        "version": 1,
        "status": "ok",
        "record_path": str(record_path),
        "requests": len(records),
        "optimized_requests": opt_reqs,
        "optimized_messages": opt_msgs,
        "bypassed_messages": byp_msgs,
        "original_request_bytes": orig_bytes,
        "request_bytes": req_bytes,
        "bytes_saved": bytes_saved,
        "bytes_saved_pct": bytes_saved_pct,
        "schema_bytes_saved": schema_saved,
        "system_bytes_saved": sys_saved,
        "tools_pruned": tools_pruned,
        "epoch_triggers": epochs,
        "grounding_injected_requests": groundings,
        "provider_usage_requests": usage_reqs,
        "input_tokens": in_tok,
        "cached_input_tokens": cached_tok,
        "output_tokens": out_tok,
        "total_tokens": total_tok,
        "cache_hit_ratio": cache_hit_ratio,
        "optimization_ms_median": med_ms,
        "optimization_ms_p95": p95_ms,
    }
    text = (
        f"stats ({record_path}): requests={len(records)} optimized_reqs={opt_reqs} "
        f"opt_msgs={opt_msgs} bypassed={byp_msgs}\n"
        f"  wire_bytes: {orig_bytes} -> {req_bytes} (saved {bytes_saved} B / {bytes_saved_pct}%)\n"
        f"  compiler: schema_saved={schema_saved} B system_saved={sys_saved} B "
        f"tools_pruned={tools_pruned} epochs={epochs} groundings={groundings}\n"
        f"  provider_usage ({usage_reqs} reqs): input={in_tok} cached={cached_tok} "
        f"output={out_tok} total={total_tok} cache_hit={cache_hit_ratio}%\n"
        f"  latency_opt_ms: median={med_ms} p95={p95_ms}\n"
    )
    _emit(payload, as_json=args.json, text=text)
    return 0


def _cmd_purge(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    if args.all:
        svc.purge_all()
        payload: dict[str, Any] = {"version": 1, "status": "ok", "purged": "all"}
        text = "purged: all Terse state for workspace\n"
    else:
        counts = svc.purge_expired()
        payload = {"version": 1, "status": "ok", **counts}
        text = f"purged: blobs={counts['blobs']} checkpoints={counts['checkpoints']}\n"
    _emit(payload, as_json=args.json, text=text)
    return 0


def _cmd_checkpoint(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    if args.checkpoint_command == "save":
        changed: list[tuple[str, str]] = []
        for item in args.changed_ref:
            ref, _, digest = item.partition("=")
            if not ref or not digest:
                print("error: --changed-ref must be REF=DIGEST", file=sys.stderr)
                return 4
            changed.append((ref, digest))
        cp = Checkpoint(
            task_id=args.task_id,
            seq=0,
            objective=args.objective,
            constraints=tuple(args.constraint),
            decisions=tuple(args.decision),
            changed_refs=tuple(changed),
            pending=tuple(args.pending),
            failures=tuple(args.failure),
            next_step=args.next_step,
            created_at=time.time(),
        )
        seq = svc.save_checkpoint(cp)
        payload = {"version": 1, "status": "ok", "seq": seq, "task_id": args.task_id}
        _emit(payload, as_json=args.json, text=f"checkpoint saved seq={seq}\n")
        return 0
    restored = svc.restore_checkpoint(args.task_id)
    if restored is None:
        print("checkpoint: unavailable", file=sys.stderr)
        return 2
    payload = {
        "version": 1,
        "status": "ok",
        "seq": restored.seq,
        "task_id": restored.task_id,
        "objective": restored.objective,
        "stale_refs": svc.checkpoint_freshness(restored),
    }
    _emit(payload, as_json=args.json, text=(svc.checkpoint_text(args.task_id) or "") + "\n")
    return 0


def _cmd_handoff(args: argparse.Namespace) -> int:
    svc = _service(Path(args.workspace))
    result = svc.build_handoff(
        objective=args.objective,
        recipient_root=(Path(args.workspace) / args.recipient)
        if not Path(args.recipient).is_absolute()
        else Path(args.recipient),
        query=args.query,
        anchors=tuple(args.anchor),
        budget_tokens=args.budget,
    )
    payload = {"version": 1, **result}
    _emit(payload, as_json=args.json, text=result["text"])
    return 0


def _read_stdin_json(*, max_bytes: int = MAX_STDIN_BYTES) -> dict[str, Any]:
    # Read the byte stream when available: a harness can send non-UTF-8 bytes
    # and a text-mode read would raise UnicodeDecodeError before any fallback.
    buffer = getattr(sys.stdin, "buffer", None)
    try:
        if buffer is not None:
            raw_bytes = buffer.read(max_bytes + 1)
            if len(raw_bytes) > max_bytes:
                LOG.warning("stdin payload exceeded %d byte bound; falling back", max_bytes)
                return {}
            raw = raw_bytes.decode("utf-8", errors="replace")
        else:
            raw = sys.stdin.read(max_bytes + 1)
    except (OSError, ValueError):
        return {}
    if len(raw) > max_bytes:
        LOG.warning("stdin payload exceeded %d byte bound; falling back", max_bytes)
        return {}
    if not raw.strip():
        return {}
    try:
        parsed = json.loads(raw)
    except (json.JSONDecodeError, RecursionError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _cmd_filter_output(args: argparse.Namespace) -> int:
    payload = _read_stdin_json()
    workspace = str(payload.get("workspace") or args.workspace)
    try:
        svc = _service(Path(workspace))
        result = svc.filter_tool_output(payload)
    except Exception as exc:  # noqa: BLE001 - bridge must safe-fallback to native output
        LOG.warning("filter-output fallback (%s)", type(exc).__name__)
        result = {"action": "pass", "output": str(payload.get("output") or "")}
    print(json.dumps(result, sort_keys=True))
    return 0


def _cmd_worker(args: argparse.Namespace) -> int:
    from terse.core.worker_protocol import IDLE_TIMEOUT_S
    from terse.worker import run_worker

    return run_worker(
        Path(args.workspace),
        stdin_fd=sys.stdin.buffer.fileno(),
        stdout_fd=sys.stdout.buffer.fileno(),
        stderr_fd=sys.stderr.buffer.fileno(),
        idle_timeout_s=(
            IDLE_TIMEOUT_S
            if args.idle_timeout_seconds is None
            else float(args.idle_timeout_seconds)
        ),
    )


def _cmd_checkpoint_text(args: argparse.Namespace) -> int:
    payload = _read_stdin_json()
    workspace = str(payload.get("workspace") or args.workspace)
    text: str | None = None
    try:
        text = _service(Path(workspace)).checkpoint_text()
    except Exception as exc:  # noqa: BLE001 - additive context only; failure adds nothing
        LOG.warning("checkpoint-text fallback (%s)", type(exc).__name__)
        text = None
    print(json.dumps({"text": text}, sort_keys=True))
    return 0


def _cmd_hook(args: argparse.Namespace) -> int:
    from terse.hooks import HANDLERS
    from terse.installer import normalize_harness

    payload = _read_stdin_json()
    result: dict[str, Any] = {}
    try:
        canonical = normalize_harness(args.harness)
        handler = HANDLERS[canonical]
        ws_raw = payload.get("cwd")
        if not isinstance(ws_raw, str) or not ws_raw:
            paths = payload.get("workspacePaths")
            if isinstance(paths, list) and paths and isinstance(paths[0], str) and paths[0]:
                ws_raw = paths[0]
            else:
                ws_raw = args.workspace
        svc = _service(Path(ws_raw)) if Path(ws_raw).is_dir() else None
        result = handler(args.event, payload, svc)
    except Exception as exc:  # noqa: BLE001 - hooks never break native execution
        LOG.warning("hook handler fallback (%s)", type(exc).__name__)
        result = {}
    print(json.dumps(result, sort_keys=True))
    return 0


def _build_intercept_config(args: argparse.Namespace) -> Any:
    from terse.core.protocols import infer_protocol_from_url
    from terse.interceptor import InterceptorConfig

    profile = getattr(args, "profile", None)
    optimize = bool(args.optimize)
    recovery_surface = args.recovery_surface
    if profile == "observe":
        optimize = False
    elif profile in ("balanced", "max"):
        optimize = True
        if recovery_surface is None:
            recovery_surface = "mcp"

    options: dict[str, Any] = {}
    if recovery_surface is not None:
        options["recovery_surface"] = recovery_surface
    if args.stream_idle_timeout is not None:
        options["stream_idle_timeout_seconds"] = args.stream_idle_timeout
    if args.max_request_bytes is not None:
        options["max_request_bytes"] = args.max_request_bytes
    if args.max_response_bytes is not None:
        options["max_response_bytes"] = args.max_response_bytes
    if args.record_decisions:
        options["record_decisions"] = True
    options["protocol"] = args.protocol
    active_ctx = args.active_context if args.active_context is not None else optimize
    options["active_context"] = active_ctx
    options["epoch_watermark_tokens"] = (
        args.epoch_watermark_tokens
        if args.epoch_watermark_tokens is not None
        else (1800 if active_ctx else 6000)
    )
    options["grounding_budget_tokens"] = args.grounding_budget_tokens
    options["prune_tools"] = args.prune_tools if args.prune_tools is not None else optimize
    options["trim_system_prompt"] = (
        bool(args.trim_system_prompt) if args.trim_system_prompt is not None else (profile == "max")
    )
    if args.protocol_caching is not None:
        options["protocol_caching"] = bool(args.protocol_caching)
    else:
        resolved_proto = (
            infer_protocol_from_url(args.upstream) if args.protocol == "auto" else args.protocol
        )
        options["protocol_caching"] = active_ctx and resolved_proto == "anthropic_messages"
    options["stateful_responses"] = bool(args.stateful_responses)
    options["adaptive_rendering"] = bool(args.adaptive_rendering)
    return InterceptorConfig(
        upstream_url=args.upstream,
        host=args.host,
        port=args.port,
        workspace=Path(args.workspace),
        optimize=optimize,
        record_path=Path(args.record) if args.record else None,
        timeout_seconds=args.timeout,
        **options,
    )


def _cmd_intercept(args: argparse.Namespace) -> int:
    from terse.interceptor import run_interceptor

    try:
        config = _build_intercept_config(args)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    run_interceptor(config)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)
    try:
        if args.command == "context":
            return _cmd_context(args)
        if args.command == "recover":
            return _cmd_recover(args)
        if args.command == "index":
            return _cmd_index(args)
        if args.command == "status":
            return _cmd_status(args)
        if args.command == "doctor":
            return _cmd_doctor(args)
        if args.command == "install":
            return _cmd_install(args, uninstall=False)
        if args.command == "uninstall":
            return _cmd_install(args, uninstall=True)
        if args.command == "setup":
            return _cmd_setup(args)
        if args.command == "stats":
            return _cmd_stats(args)
        if args.command == "purge":
            return _cmd_purge(args)
        if args.command == "checkpoint":
            return _cmd_checkpoint(args)
        if args.command == "handoff":
            return _cmd_handoff(args)
        if args.command == "mcp":
            from terse.mcp_server import run_server

            run_server(Path(args.workspace), eval_run_id=args.eval_run_id)
            return 0
        if args.command == "intercept":
            return _cmd_intercept(args)
        if args.command == "filter-output":
            return _cmd_filter_output(args)
        if args.command == "worker":
            return _cmd_worker(args)
        if args.command == "checkpoint-text":
            return _cmd_checkpoint_text(args)
        if args.command == "hook":
            return _cmd_hook(args)
    except CorruptStoreError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    except InstallConflictError as exc:
        print(f"conflict: {exc}", file=sys.stderr)
        return 3
    except DeniedError as exc:
        print(f"denied: {exc}", file=sys.stderr)
        return 3
    except TerseError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 4
    return 4


if __name__ == "__main__":
    raise SystemExit(main())
