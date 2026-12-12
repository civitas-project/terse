"""Real MCP stdio protocol test via the official SDK client (ARCH §8)."""

import asyncio
import json
import sys

from mcp import ClientSession
from mcp.client.stdio import StdioServerParameters, stdio_client

from terse.application import TerseService


def result_is_error(result) -> bool:
    return bool(getattr(result, "is_error", getattr(result, "isError", False)))


def extract_payload(result) -> dict:
    if getattr(result, "structuredContent", None):
        return result.structuredContent
    for content in result.content:
        text = getattr(content, "text", None)
        if text:
            return json.loads(text)
    raise AssertionError(f"no payload in MCP result: {result}")


async def exercise(ws) -> dict:
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "terse", "mcp", "--workspace", str(ws)],
        cwd=str(ws),
    )
    outcomes: dict = {}
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        tools = await session.list_tools()
        outcomes["tool_names"] = sorted(t.name for t in tools.tools)
        ctx = await session.call_tool("context", {"query": "allocate"})
        outcomes["is_error"] = result_is_error(ctx)
        outcomes["context"] = extract_payload(ctx)
        svc = TerseService(ws)
        ref = svc.source_ref("a.py")
        assert ref is not None
        rec = await session.call_tool("recover", {"ref": ref.ref_id})
        outcomes["recover"] = extract_payload(rec)
        # forged workspace argument must not widen the configured root
        try:
            forged = await session.call_tool("context", {"query": "allocate", "workspace": "/etc"})
            outcomes["forged_is_error"] = result_is_error(forged)
            if not result_is_error(forged):
                outcomes["forged_payload"] = extract_payload(forged)
        except Exception as exc:  # noqa: BLE001 - validation error is a pass
            outcomes["forged_is_error"] = True
            outcomes["forged_error"] = type(exc).__name__
    return outcomes


def test_mcp_initialize_list_and_call(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(size):\n    return size\n" + "# pad\n" * 40)
    outcomes = asyncio.run(exercise(ws))
    assert outcomes["tool_names"] == ["context", "recover"]
    assert outcomes["is_error"] is False
    assert outcomes["context"]["items"]
    recovered = outcomes["recover"]
    assert recovered["status"] == "ok"
    import base64

    assert base64.b64decode(recovered["content_b64"]) == (ws / "a.py").read_bytes()
    # Either validation rejects the forged arg, or (SDK v2 behavior) it is
    # ignored and the result stays bound to the server-configured workspace.
    if outcomes["forged_is_error"] is not True:
        assert outcomes["forged_payload"].get("workspace_id") == outcomes["context"].get(
            "workspace_id"
        )
