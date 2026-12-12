"""OpenCode bridge fixture contracts executed under bun (ARCH §9, M4).

The bridge is transport-only: it must transform via Python when enabled and
snapshot-authorized, fall back to the native result on timeout/missing
Python, and register nothing while disabled.
"""

import json
import shutil
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent

PYTEST_BIG = (
    "tests/test_pad.py .....\n" * 40
    + """FAILED tests/test_a.py::test_alloc - assert 112 == 128
E       assert 112 == 128
========================= 1 failed, 3 passed in 0.42s =========================
"""
)

HARNESS = """
const mode = process.argv[2];
const ws = process.argv[3];
const python = process.argv[4];
const bridge = (await import("./bridge/index.ts")).default;
const registered = [];
const ctxFor = (options) => ({
  options,
  location: { directory: ws },
  tool: { hook: async (name, fn) => {
    registered.push({ domain: "tool", name, fn });
    return { dispose: async () => {} };
  } },
  session: { hook: async (name, fn) => {
    registered.push({ domain: "session", name, fn });
    return { dispose: async () => {} };
  } },
});
const out = { registered: [] };
if (mode === "disabled") {
  await bridge.setup(ctxFor({}));
  out.registered = registered.map((r) => r.domain + ":" + r.name);
} else if (mode === "transform") {
  await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: true, timeoutMs: 15000,
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await hook.fn(event);
  out.result_prefix = String(event.result).slice(0, 20);
  out.result_has_failure = String(event.result).includes("test_alloc");
} else if (mode === "v2error") {
  await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: true, timeoutMs: 15000,
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = {
    status: "error", tool: "bash", result: process.env.TERSE_TEST_OUTPUT,
    error: { message: "tool failed" },
  };
  await hook.fn(event);
  out.result_prefix = String(event.result).slice(0, 140);
} else if (mode === "v1") {
  const hooks = await bridge.server(
    { directory: ws },
    { enabled: true, pythonCommand: python, snapshotOriginal: true, timeoutMs: 15000 },
  );
  const output = { output: process.env.TERSE_TEST_OUTPUT, metadata: { exitCode: 1 } };
  await hooks["tool.execute.after"]({ tool: "bash" }, output);
  out.result_prefix = String(output.output).slice(0, 60);
  out.result_has_failure = String(output.output).includes("test_alloc");
} else if (mode === "timeout") {
  await bridge.setup(ctxFor({
    enabled: true, pythonCommand: "/nonexistent/terse-python",
    snapshotOriginal: true, timeoutMs: 300,
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await hook.fn(event);
  out.unchanged = event.result === process.env.TERSE_TEST_OUTPUT;
} else if (mode === "sync_spawn_error") {
  await bridge.setup(ctxFor({
    enabled: true, pythonCommand: "python3\0bad",
    snapshotOriginal: true, timeoutMs: 300,
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await hook.fn(event);
  out.unchanged = event.result === process.env.TERSE_TEST_OUTPUT;
}
console.log(JSON.stringify(out));
"""


def run_harness(tmp_path: Path, mode: str) -> dict:
    bun = shutil.which("bun")
    assert bun is not None, "bun runtime required to execute the TS bridge fixture"
    work = tmp_path / "bridge-fixture"
    (work / "bridge").mkdir(parents=True)
    shutil.copy(REPO / "bridges" / "opencode" / "index.ts", work / "bridge" / "index.ts")
    (work / "harness.ts").write_text(HARNESS)
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    (ws / "a.py").write_text("def allocate(n):\n    return n\n")
    import os

    env = {"TERSE_TEST_OUTPUT": PYTEST_BIG, "PATH": os.environ.get("PATH", "")}
    proc = subprocess.run(
        [bun, str(work / "harness.ts"), mode, str(ws), sys.executable],
        cwd=str(work),
        capture_output=True,
        text=True,
        timeout=90,
        env={**__import__("os").environ, **env},
    )
    assert proc.returncode == 0, proc.stderr[-2000:]
    return json.loads(proc.stdout.strip().splitlines()[-1])


def test_bridge_asset_shape() -> None:
    text = (REPO / "bridges" / "opencode" / "index.ts").read_text()
    assert "execute.after" in text
    assert "enabled !== true" in text  # disabled unless explicitly enabled
    assert "filter-output" in text  # delegates business logic to Python


def test_bridge_disabled_registers_nothing(tmp_path) -> None:
    out = run_harness(tmp_path, "disabled")
    assert out["registered"] == []


def test_bridge_transforms_via_python_when_enabled(tmp_path) -> None:
    out = run_harness(tmp_path, "transform")
    assert out["result_prefix"].startswith("terse-filtered:")
    assert out["result_has_failure"] is True


def test_bridge_v2_error_reports_failure_status(tmp_path) -> None:
    out = run_harness(tmp_path, "v2error")
    assert out["result_prefix"].startswith("terse-filtered:")
    assert "status=failure" in out["result_prefix"]


def test_bridge_v1_server_path_transforms_with_exit_code(tmp_path) -> None:
    out = run_harness(tmp_path, "v1")
    assert out["result_prefix"].startswith("terse-filtered:")
    assert out["result_has_failure"] is True


def test_bridge_timeout_falls_back_to_native(tmp_path) -> None:
    out = run_harness(tmp_path, "timeout")
    assert out["unchanged"] is True


def test_bridge_sync_spawn_throw_falls_back_without_tdz_error(tmp_path) -> None:
    out = run_harness(tmp_path, "sync_spawn_error")
    assert out["unchanged"] is True
