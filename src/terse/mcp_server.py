"""MCP server (official Python SDK): minimal bounded tool surface.

Tools: `context` and `recover` only. The workspace is fixed by server
configuration (`--workspace` at launch), never by tool arguments supplied by
the model, and refs are resolved through that workspace's authorization
policy. Stdout carries protocol messages only (SDK-owned); nothing here
prints to stdout.
"""

from __future__ import annotations

import os
from pathlib import Path

from mcp.server.mcpserver import MCPServer

from terse import __version__
from terse.application import TerseService
from terse.core.context import Fidelity


def _snapshot_enabled() -> bool:
    return os.environ.get("TERSE_SNAPSHOT_BLOBS") == "1"


def build_server(workspace: Path, *, eval_run_id: str | None = None) -> MCPServer:
    resolved_run_id = eval_run_id or os.environ.get("TERSE_EVAL_RUN_ID") or None
    service = TerseService(
        workspace.resolve(),
        snapshot_blobs=_snapshot_enabled(),
        record_decisions=bool(resolved_run_id),
        eval_run_id=resolved_run_id,
    )
    server = MCPServer(
        name="terse",
        version=__version__,
        instructions=(
            "Terse recoverable context tools. `context` returns versioned, "
            "budgeted excerpts with explicit partial/unknown coverage. "
            "`recover` returns exact bytes or targeted `pattern` / "
            "`line_start`-`line_end` slices for an opaque ref, or reports "
            "stale/expired/unavailable/denied. Reduced views are never "
            "authoritative originals."
        ),
    )

    @server.tool()
    def context(
        query: str = "",
        anchors: list[str] | None = None,
        fidelity: str = "auto",
        budget_tokens: int | None = None,
        high_risk: bool = False,
        expand_hops: int = 2,
        max_candidates: int = 64,
    ) -> dict[str, object]:
        """Retrieve versioned context for a query and/or symbol anchors."""
        if len(query) > 4096 or len(anchors or []) > 32:
            raise ValueError("query/anchors exceed MCP bounds")
        if budget_tokens is not None and budget_tokens < 0:
            raise ValueError("budget_tokens must be >= 0")
        if not (0 <= expand_hops <= 8) or not (1 <= max_candidates <= 512):
            raise ValueError("expand_hops/max_candidates out of bounds")
        try:
            resolved_fidelity = Fidelity(fidelity)
        except ValueError as exc:
            raise ValueError(f"unknown fidelity: {fidelity!r}") from exc
        bundle = service.build_context(
            query=query,
            anchors=tuple(anchors or ()),
            fidelity=resolved_fidelity,
            budget_tokens=budget_tokens,
            high_risk=high_risk,
            expand_hops=expand_hops,
            max_candidates=max_candidates,
        )
        return bundle.to_dict()

    @server.tool()
    def recover(
        ref: str,
        version: str | None = None,
        start: int | None = None,
        end: int | None = None,
        line_start: int | None = None,
        line_end: int | None = None,
        pattern: str | None = None,
        context_lines: int = 2,
        max_bytes: int | None = None,
    ) -> dict[str, object]:
        """Recover exact bytes or targeted line/pattern slices for an opaque ref."""
        if pattern is not None and len(pattern) > 512:
            raise ValueError("pattern exceeds 512 chars")
        if not (0 <= context_lines <= 20):
            raise ValueError("context_lines must be within 0..20")
        if max_bytes is not None and max_bytes <= 0:
            raise ValueError("max_bytes must be > 0")
        result = service.recover(
            ref,
            expected_version=version,
            start=start,
            end=end,
            line_start=line_start,
            line_end=line_end,
            pattern=pattern,
            context_lines=context_lines,
            max_bytes=max_bytes,
        )
        return result.to_dict()

    return server


def run_server(workspace: Path, *, eval_run_id: str | None = None) -> None:
    server = build_server(workspace, eval_run_id=eval_run_id)
    server.run(transport="stdio")
