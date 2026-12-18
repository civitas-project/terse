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

import pytest

from terse.application import TerseService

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
const wire = (await import("./bridge/index.ts")).TerseWorkerWire;
const registered = [];
const ctxFor = (options, directory = ws) => ({
  options,
  location: { directory },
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
const lastHook = () => registered.filter((r) => r.name === "execute.after").at(-1);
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
} else if (mode === "worker_transform") {
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: true,
    timeoutMs: 15000, transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const events = [
    { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT },
    { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT },
  ];
  // Concurrent first calls exercise single-flight startup.
  await Promise.all(events.map((event) => hook.fn(event)));
  out.results = events.map((event) => String(event.result).slice(0, 20));
  out.teardown = typeof teardown === "function";
  if (typeof teardown === "function") await teardown();
} else if (mode === "worker_v1") {
  const hooks = await bridge.server(
    { directory: ws },
    { enabled: true, pythonCommand: python, snapshotOriginal: true,
      timeoutMs: 15000, transport: "worker" },
  );
  const output = { output: process.env.TERSE_TEST_OUTPUT, metadata: { exitCode: 1 } };
  await hooks["tool.execute.after"]({ tool: "bash" }, output);
  out.result_prefix = String(output.output).slice(0, 60);
} else if (mode === "worker_snapshot_gate") {
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: false,
    timeoutMs: 15000, transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await hook.fn(event);
  out.unchanged = event.result === process.env.TERSE_TEST_OUTPUT;
  if (typeof teardown === "function") await teardown();
} else if (mode === "worker_fake") {
  const count = Number(process.env.TERSE_FAKE_CALLS ?? "1");
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: process.env.TERSE_FAKE_PYTHON,
    snapshotOriginal: true,
    timeoutMs: Number(process.env.TERSE_FAKE_TIMEOUT ?? "5000"),
    transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const started = Date.now();
  const tasks = Array.from({ length: count }, () => async () => {
    const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
    await hook.fn(event);
    const raw = String(event.result);
    return {
      preview: raw.slice(0, 40),
      transformed: raw.startsWith("fake transform"),
      unchanged: raw === process.env.TERSE_TEST_OUTPUT,
    };
  });
  const results = [];
  if (process.env.TERSE_FAKE_SEQUENTIAL === "1") {
    for (const [i, task] of tasks.entries()) {
      if (i > 0 && process.env.TERSE_FAKE_DELAY_MS) {
        await new Promise((r) => setTimeout(r, Number(process.env.TERSE_FAKE_DELAY_MS)));
      }
      results.push(await task());
    }
  } else {
    results.push(...(await Promise.all(tasks.map((task) => task()))));
  }
  out.elapsed_ms = Date.now() - started;
  out.results = results.map((r) => r.preview);
  out.transformed = results.filter((r) => r.transformed).length;
  out.unchanged = results.filter((r) => r.unchanged).length;
  if (typeof teardown === "function") await teardown();
} else if (mode === "worker_repeat") {
  out.results = [];
  for (let i = 0; i < 2; i++) {
    const teardown = await bridge.setup(ctxFor({
      enabled: true, pythonCommand: python, snapshotOriginal: true,
      timeoutMs: 15000, transport: "worker",
    }));
    const hook = lastHook();
    const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
    await hook.fn(event);
    out.results.push(String(event.result).slice(0, 20));
    if (typeof teardown === "function") await teardown();
  }
} else if (mode === "worker_two_workspaces") {
  const ws2 = process.env.TERSE_SECOND_WS;
  const t1 = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: true,
    timeoutMs: 15000, transport: "worker",
  }, ws));
  const t2 = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: python, snapshotOriginal: true,
    timeoutMs: 15000, transport: "worker",
  }, ws2));
  const hooks = registered.filter((r) => r.name === "execute.after");
  const e1 = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  const e2 = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await Promise.all([hooks[0].fn(e1), hooks[1].fn(e2)]);
  out.results = [String(e1.result).slice(0, 20), String(e2.result).slice(0, 20)];
  if (typeof t1 === "function") await t1();
  if (typeof t2 === "function") await t2();
} else if (mode === "capture_request") {
  const transport = process.env.TERSE_CAPTURE_TRANSPORT ?? "oneshot";
  const options = {
    enabled: true, pythonCommand: process.env.TERSE_FAKE_PYTHON,
    snapshotOriginal: true, timeoutMs: 15000, transport,
  };
  if (process.env.TERSE_ADAPTIVE_RAW !== undefined) {
    options.adaptiveRendering = JSON.parse(process.env.TERSE_ADAPTIVE_RAW);
  }
  const teardown = await bridge.setup(ctxFor(options));
  const hook = registered.find((r) => r.name === "execute.after");
  const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
  await hook.fn(event);
  out.result_prefix = String(event.result).slice(0, 20);
  if (typeof teardown === "function") await teardown();
} else if (mode === "oversize_isolate") {
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: process.env.TERSE_FAKE_PYTHON,
    snapshotOriginal: true, timeoutMs: 15000, transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const big = "x".repeat(9 * 1024 * 1024);
  const normal = process.env.TERSE_TEST_OUTPUT;
  const order = process.env.TERSE_ORDER === "normal_first" ? [normal, big] : [big, normal];
  const events = order.map((text) => ({ status: "completed", tool: "bash", result: text }));
  await Promise.all(events.map((event) => hook.fn(event)));
  out.results = events.map((event, index) =>
    String(event.result) === order[index] ? "unchanged" : String(event.result).slice(0, 20));
  if (typeof teardown === "function") await teardown();
} else if (mode === "oversize_boundary") {
  const fs = await import("node:fs");
  const writesFile = process.env.TERSE_WRITES_FILE;
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: process.env.TERSE_FAKE_PYTHON,
    snapshotOriginal: true, timeoutMs: 15000, transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const written = () => {
    if (!fs.existsSync(writesFile)) return [];
    return fs.readFileSync(writesFile, "utf-8").trim().split("\\n").filter(Boolean).map(Number);
  };
  const send = async (text) => {
    const event = { status: "completed", tool: "bash", result: text };
    await hook.fn(event);
    return event.result !== text;
  };
  // Warm the child and move the sequence into a stable two-digit ID range.
  for (let i = 0; i < 10; i++) await send("small");
  const max = 8 * 1024 * 1024;
  let low = max - 2048;
  let high = max;
  const lowAccepted = await send("x".repeat(low));
  const highAccepted = await send("x".repeat(high));
  out.low_accepted = lowAccepted;
  out.high_accepted = highAccepted;
  while (high - low > 1) {
    const mid = Math.floor((low + high) / 2);
    if (await send("x".repeat(mid))) low = mid;
    else high = mid;
  }
  const received = written();
  out.max_frame = Math.max(...received);
  out.boundary_low = low;
  out.boundary_high = high;
  const countBefore = written().length;
  out.cap_minus_one = await send("x".repeat(low - 1));
  out.cap = await send("x".repeat(low));
  out.cap_plus_one = await send("x".repeat(high));
  const frames = written();
  out.frames_at_boundary = frames.slice(-2);
  out.rejected_writes = frames.length - countBefore;
  const beforeBig = written().length;
  out.nine_mib = await send("x".repeat(9 * 1024 * 1024));
  out.nine_mib_writes = written().length - beforeBig;
  const beforeUnicode = written().length;
  out.multibyte = await send("\u00e9".repeat(4 * 1024 * 1024));
  out.multibyte_writes = written().length - beforeUnicode;
  const beforeEscape = written().length;
  out.escape_expansion = await send('"'.repeat(5 * 1024 * 1024));
  out.escape_writes = written().length - beforeEscape;
  const beforeCommand = written().length;
  const event = {
    status: "completed", tool: "bash", result: "tiny",
    input: { command: "c".repeat(9 * 1024 * 1024) },
  };
  await hook.fn(event);
  out.command_unchanged = event.result === "tiny";
  out.command_writes = written().length - beforeCommand;
  if (typeof teardown === "function") await teardown();
} else if (mode === "oversize_first") {
  const fs = await import("node:fs");
  const teardown = await bridge.setup(ctxFor({
    enabled: true, pythonCommand: process.env.TERSE_FAKE_PYTHON,
    snapshotOriginal: true, timeoutMs: 15000, transport: "worker",
  }));
  const hook = registered.find((r) => r.name === "execute.after");
  const big = "x".repeat(9 * 1024 * 1024);
  const event = { status: "completed", tool: "bash", result: big };
  const started = Date.now();
  await hook.fn(event);
  out.elapsed_ms = Date.now() - started;
  out.unchanged = event.result === big;
  out.starts = fs.existsSync(process.env.TERSE_STARTS_FILE)
    ? fs.readFileSync(process.env.TERSE_STARTS_FILE, "utf-8")
        .trim().split("\\n").filter(Boolean).length
    : 0;
  if (typeof teardown === "function") await teardown();
} else if (mode === "oversize_concurrent") {
  const fs = await import("node:fs");
  const v1 = process.env.TERSE_PLUGIN === "v1";
  const options = {
    enabled: true, pythonCommand: process.env.TERSE_WRAPPER,
    snapshotOriginal: true, timeoutMs: 15000, transport: "worker",
  };
  const hooks = v1 ? await bridge.server({ directory: ws }, options) : null;
  const teardown = v1 ? undefined : await bridge.setup(ctxFor(options));
  const hook = v1 ? null : registered.find((r) => r.name === "execute.after");
  const call = async (text) => {
    if (v1) {
      const failed = text === process.env.TERSE_TEST_OUTPUT;
      const output = { output: text, metadata: { exitCode: failed ? 1 : 0 } };
      await hooks["tool.execute.after"]({ tool: "bash" }, output);
      return output.output;
    }
    const event = { status: "completed", tool: "bash", result: text };
    await hook.fn(event);
    return event.result;
  };
  out.warm_prefix = String(await call(process.env.TERSE_TEST_OUTPUT)).slice(0, 20);
  const big = "x".repeat(9 * 1024 * 1024);
  const normal = process.env.TERSE_TEST_OUTPUT;
  const order = process.env.TERSE_ORDER === "normal_first" ? [normal, big] : [big, normal];
  const results = await Promise.all(order.map((text) => call(text)));
  const normalResult = results[order.indexOf(normal)];
  const bigResult = results[order.indexOf(big)];
  out.normal_output = String(normalResult);
  out.big_unchanged = bigResult === big;
  const starts = () => fs.existsSync(process.env.TERSE_STARTS_FILE)
    ? fs.readFileSync(process.env.TERSE_STARTS_FILE, "utf-8").trim().split("\\n").filter(Boolean)
    : [];
  out.starts = starts().length;
  out.pid_alive = (() => {
    const pid = Number(starts().at(-1));
    if (!pid) return false;
    try { process.kill(pid, 0); return true; } catch { return false; }
  })();
  out.after_prefix = String(await call(process.env.TERSE_TEST_OUTPUT)).slice(0, 20);
  out.starts_after = starts().length;
  if (typeof teardown === "function") await teardown();
} else if (mode === "matrix") {
  const fs = await import("node:fs");
  const v1 = process.env.TERSE_PLUGIN === "v1";
  const transport = process.env.TERSE_TRANSPORT ?? "oneshot";
  const options = {
    enabled: true, pythonCommand: process.env.TERSE_WRAPPER,
    snapshotOriginal: true, timeoutMs: 20000, transport,
  };
  if (process.env.TERSE_ADAPTIVE === "1") options.adaptiveRendering = true;
  const hooks = v1 ? await bridge.server({ directory: ws }, options) : null;
  const teardown = v1 ? undefined : await bridge.setup(ctxFor(options));
  const hook = v1 ? null : registered.find((r) => r.name === "execute.after");
  const call = async (text, failed) => {
    if (v1) {
      const output = { output: text, metadata: { exitCode: failed ? 1 : 0 } };
      await hooks["tool.execute.after"]({ tool: "bash" }, output);
      return output.output;
    }
    const event = { status: failed ? "error" : "completed", tool: "bash", result: text };
    await hook.fn(event);
    return event.result;
  };
  const starts = () => fs.existsSync(process.env.TERSE_STARTS_FILE)
    ? fs.readFileSync(process.env.TERSE_STARTS_FILE, "utf-8")
        .trim().split("\\n").filter(Boolean)
    : [];
  const refOf = (text) => (text.match(/blob:[0-9a-f]{64}/) || [null])[0];
  const normal = String(await call(process.env.TERSE_TEST_OUTPUT, true));
  out.normal_prefix = normal.slice(0, 20);
  out.normal_ref = refOf(normal);
  const numeric = String(await call(process.env.TERSE_NUMERIC, false));
  out.numeric_unchanged = numeric === process.env.TERSE_NUMERIC;
  out.numeric_literals = (process.env.TERSE_NUMERIC_LITERALS ?? "")
    .split(",").filter(Boolean).every((lit) => numeric.includes('"n":' + lit));
  out.numeric_ref = refOf(numeric);
  const beforeOversized = starts().length;
  const big = "x".repeat(9 * 1024 * 1024);
  out.oversized_unchanged = String(await call(big, false)) === big;
  out.oversized_starts = starts().length - beforeOversized;
  const secret = "-----BEGIN RSA PRIVATE KEY-----\\n" + "A".repeat(900) + "\\n";
  out.secret_unchanged = String(await call(secret, false)) === secret;
  out.starts = starts().length;
  out.teardown = typeof teardown === "function";
  if (typeof teardown === "function") await teardown();
} else if (mode === "wire_fixtures") {
  const fs = await import("node:fs/promises");
  const manifest = JSON.parse(
    await fs.readFile(process.env.TERSE_WIRE_FIXTURES, "utf-8"),
  );
  const chunkBytes = (chunk) =>
    typeof chunk === "string"
      ? Buffer.from(chunk, "utf-8")
      : Buffer.from(chunk.hex, "hex");
  const canonical = (value) => {
    if (Array.isArray(value)) return value.map(canonical);
    if (value && typeof value === "object") {
      return Object.fromEntries(
        Object.keys(value).sort().map((k) => [k, canonical(value[k])]),
      );
    }
    return value;
  };
  const same = (a, b) => JSON.stringify(canonical(a)) === JSON.stringify(canonical(b));
  const failures = [];
  for (const c of manifest.stream_cases) {
    const reader = new wire.WireReader();
    const frames = [];
    let error = null;
    if (c.special === "oversized_without_lf") {
      const result = reader.feed(
        Buffer.concat([Buffer.from("{"), Buffer.alloc(wire.MAX_FRAME_BYTES, 0x78)]),
      );
      if (result.overflow) error = "frame_too_large";
    } else {
      for (const chunk of c.chunks) {
        const result = reader.feed(chunkBytes(chunk));
        for (const line of result.lines) {
          try {
            frames.push(wire.parseLine(line));
          } catch (e) {
            error = String(e.message);
            break;
          }
        }
        if (error === null && result.overflow) error = "frame_too_large";
        if (error !== null) break;
      }
      if (error === null && c.eof && reader.pending > 0) error = "eof_within_frame";
    }
    if (!same(frames, c.frames) || error !== c.error) {
      failures.push(c.name + ": " + JSON.stringify({ frames, error }));
    }
  }
  for (const c of manifest.reply_cases) {
    const ok = wire.validReply(c.frame) && c.frame.id === c.expected_id;
    if (ok !== c.ok) failures.push(c.name + ": reply mismatch");
  }
  out.failures = failures;
}
console.log(JSON.stringify(out));
"""


def run_harness(tmp_path: Path, mode: str, *, env_overrides: dict[str, str] | None = None) -> dict:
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
    if env_overrides:
        env.update(env_overrides)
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


FAKE_WORKER = """\
#!/usr/bin/env python3
import json, os, sys, time
mode = os.environ.get("TERSE_FAKE_MODE", "ok")
REF = "blob:" + "a" * 64
CRASH_MARKER = os.path.join(os.path.dirname(os.path.abspath(__file__)), ".crashed")
def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()
send({"v": 1, "type": "ready"})
if mode == "die_after_ready":
    try:
        os.close(0)
    except OSError:
        pass
    time.sleep(0.2)
    sys.exit(1)
count = 0
for line in sys.stdin:
    try:
        req = json.loads(line)
    except Exception:
        continue
    if req.get("type") == "shutdown":
        send({"v": 1, "type": "bye", "id": req.get("id")})
        break
    if req.get("type") != "request":
        continue
    count += 1
    if mode == "crash" and count == 1 and not os.path.exists(CRASH_MARKER):
        open(CRASH_MARKER, "w").close()
        send({"v": 1, "type": "response", "id": req["id"], "action": "transform",
              "output": "fake transform\\n[exact original retained: ref=" + REF + "]",
              "recover_ref": REF})
        sys.exit(1)
    if mode == "mismatch":
        send({"v": 1, "type": "response", "id": "wrong-id", "action": "pass"})
        continue
    if mode == "silent":
        continue
    if mode == "stderr_flood":
        sys.stderr.write("x" * (2 * 1024 * 1024))
        sys.stderr.flush()
        mode = "ok"
    if mode == "blocked":
        time.sleep(30)
        continue
    send({"v": 1, "type": "response", "id": req["id"], "action": "transform",
          "output": "fake transform\\n[exact original retained: ref=" + REF + "]",
          "recover_ref": REF})
"""


def write_fake_worker(tmp_path: Path) -> Path:
    fake = tmp_path / "fake-python"
    fake.write_text(FAKE_WORKER)
    fake.chmod(0o755)
    return fake


INSTRUMENTED_PYTHON = """\
#!/usr/bin/env python3
import json, os, sys

def log(path, text):
    if path:
        with open(path, "a", encoding="utf-8") as fh:
            fh.write(text)

args = sys.argv[1:]
worker = "worker" in args
starts = os.environ.get("TERSE_STARTS_FILE")
writes = os.environ.get("TERSE_WRITES_FILE")
capture = os.environ.get("TERSE_CAPTURE_FILE")
ref = "blob:" + "a" * 64

if not worker:
    raw = sys.stdin.buffer.read()
    log(capture, raw.decode("utf-8", "replace") + "\\n")
    sys.stdout.write(json.dumps({"action": "pass"}) + "\\n")
    sys.exit(0)

log(starts, str(os.getpid()) + "\\n")

def send(obj):
    sys.stdout.write(json.dumps(obj) + "\\n")
    sys.stdout.flush()

send({"v": 1, "type": "ready"})
for line in sys.stdin.buffer:
    frame = line.rstrip(b"\\n")
    log(writes, str(len(frame)) + "\\n")
    log(capture, frame.decode("utf-8", "replace") + "\\n")
    if len(frame) > 8 * 1024 * 1024:
        sys.exit(1)
    try:
        request = json.loads(frame)
    except Exception:
        continue
    if request.get("type") == "shutdown":
        send({"v": 1, "type": "bye", "id": request.get("id")})
        break
    if request.get("type") != "request":
        continue
    send({"v": 1, "type": "response", "id": request["id"], "action": "transform",
          "output": "terse-filtered: tiny\\n[exact original retained: ref=" + ref + "]",
          "recover_ref": ref})
"""


def write_instrumented_python(tmp_path: Path) -> Path:
    fake = tmp_path / "instrumented-python"
    fake.write_text(INSTRUMENTED_PYTHON)
    fake.chmod(0o755)
    return fake


@pytest.mark.parametrize("transport", ["oneshot", "worker"])
@pytest.mark.parametrize(
    ("raw", "enabled"),
    [(None, False), ("false", False), ("true", True), ('"true"', False), ('{"x":1}', False)],
)
def test_bridge_forwards_adaptive_renderer_option(
    tmp_path, transport: str, raw: str | None, enabled: bool
) -> None:
    fake = write_instrumented_python(tmp_path)
    capture = tmp_path / "capture.jsonl"
    overrides = {
        "TERSE_FAKE_PYTHON": str(fake),
        "TERSE_CAPTURE_FILE": str(capture),
        "TERSE_CAPTURE_TRANSPORT": transport,
    }
    if raw is not None:
        overrides["TERSE_ADAPTIVE_RAW"] = raw
    run_harness(tmp_path, "capture_request", env_overrides=overrides)
    first = capture.read_text().splitlines()[0]
    frame = json.loads(first)
    payload = frame["payload"] if frame.get("type") == "request" else frame
    assert (payload.get("adaptive") is True) is enabled


def test_bridge_worker_oversized_frame_does_not_strand_queued_job(tmp_path) -> None:
    fake = write_instrumented_python(tmp_path)
    starts = tmp_path / "starts.txt"
    writes = tmp_path / "writes.txt"
    out = run_harness(
        tmp_path,
        "oversize_isolate",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_STARTS_FILE": str(starts),
            "TERSE_WRITES_FILE": str(writes),
        },
    )
    # The normal job queued behind the oversized frame still transforms.
    assert out["results"][1].startswith("terse-filtered:")
    # The oversized frame is rejected locally: it never reaches the child.
    written = [int(n) for n in writes.read_text().split()]
    assert written and all(n <= 8 * 1024 * 1024 for n in written)
    assert len(starts.read_text().split()) == 1


def test_bridge_consumes_shared_wire_fixtures(tmp_path) -> None:
    fixtures = REPO / "tests" / "fixtures" / "worker_wire" / "wire_cases.json"
    out = run_harness(
        tmp_path, "wire_fixtures", env_overrides={"TERSE_WIRE_FIXTURES": str(fixtures)}
    )
    assert out["failures"] == []


def assert_no_orphans(workspace: Path) -> None:
    import time

    deadline = time.monotonic() + 5
    while True:
        proc = subprocess.run(["ps", "-eo", "args="], capture_output=True, text=True)
        leftovers = [
            line
            for line in proc.stdout.splitlines()
            if "terse worker" in line and str(workspace) in line
        ]
        if not leftovers:
            return
        assert time.monotonic() < deadline, leftovers
        time.sleep(0.1)


def test_bridge_worker_transport_transforms_and_disposes(tmp_path) -> None:
    out = run_harness(tmp_path, "worker_transform")
    assert len(out["results"]) == 2
    assert all(r.startswith("terse-filtered:") for r in out["results"])
    assert out["teardown"] is True
    assert_no_orphans(tmp_path / "ws")


def test_bridge_worker_v1_transport_transforms(tmp_path) -> None:
    out = run_harness(tmp_path, "worker_v1")
    assert out["result_prefix"].startswith("terse-filtered:")
    assert_no_orphans(tmp_path / "ws")


def test_bridge_worker_respects_snapshot_gate(tmp_path) -> None:
    out = run_harness(tmp_path, "worker_snapshot_gate")
    assert out["unchanged"] is True


def test_bridge_worker_repeated_setup_disposal(tmp_path) -> None:
    out = run_harness(tmp_path, "worker_repeat")
    assert len(out["results"]) == 2
    assert all(r.startswith("terse-filtered:") for r in out["results"])
    assert_no_orphans(tmp_path / "ws")


def test_bridge_worker_two_workspaces(tmp_path) -> None:
    second = tmp_path / "ws2"
    second.mkdir()
    out = run_harness(
        tmp_path, "worker_two_workspaces", env_overrides={"TERSE_SECOND_WS": str(second)}
    )
    assert all(r.startswith("terse-filtered:") for r in out["results"])
    assert_no_orphans(tmp_path / "ws")
    assert_no_orphans(second)


def _fake_run(tmp_path: Path, mode: str, **env: str) -> dict:
    fake = write_fake_worker(tmp_path)
    return run_harness(
        tmp_path,
        "worker_fake",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_FAKE_MODE": mode,
            **env,
        },
    )


def test_bridge_worker_queue_saturation_settles_native(tmp_path) -> None:
    out = _fake_run(tmp_path, "silent", TERSE_FAKE_CALLS="20", TERSE_FAKE_TIMEOUT="300")
    assert out["unchanged"] == 20
    assert out["transformed"] == 0
    assert out["elapsed_ms"] < 5000


def test_bridge_worker_crash_then_restart_recovers(tmp_path) -> None:
    out = _fake_run(
        tmp_path,
        "crash",
        TERSE_FAKE_CALLS="2",
        TERSE_FAKE_TIMEOUT="5000",
        TERSE_FAKE_SEQUENTIAL="1",
        TERSE_FAKE_DELAY_MS="400",
    )
    assert len(out["results"]) == 2
    assert out["results"][-1].startswith("fake transform")


def test_bridge_worker_mismatched_id_fails_fast(tmp_path) -> None:
    out = _fake_run(tmp_path, "mismatch", TERSE_FAKE_CALLS="1", TERSE_FAKE_TIMEOUT="5000")
    assert out["unchanged"] == 1
    assert out["elapsed_ms"] < 4000


def test_bridge_worker_stderr_flood_does_not_block(tmp_path) -> None:
    out = _fake_run(tmp_path, "stderr_flood", TERSE_FAKE_CALLS="1", TERSE_FAKE_TIMEOUT="5000")
    assert out["transformed"] == 1


def test_bridge_worker_blocked_stdin_settles_within_deadline(tmp_path) -> None:
    huge = "x" * (96 * 1024)
    fake = write_fake_worker(tmp_path)
    out = run_harness(
        tmp_path,
        "worker_fake",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_FAKE_MODE": "blocked",
            "TERSE_FAKE_CALLS": "1",
            "TERSE_FAKE_TIMEOUT": "500",
            "TERSE_TEST_OUTPUT": huge,
        },
    )
    assert out["unchanged"] == 1
    assert out["elapsed_ms"] < 4000


def test_bridge_worker_child_death_during_write_falls_back(tmp_path) -> None:
    """A write racing child death must settle native, never crash the host."""
    huge = "x" * (96 * 1024)
    fake = write_fake_worker(tmp_path)
    out = run_harness(
        tmp_path,
        "worker_fake",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_FAKE_MODE": "die_after_ready",
            "TERSE_FAKE_CALLS": "1",
            "TERSE_FAKE_TIMEOUT": "3000",
            "TERSE_TEST_OUTPUT": huge,
        },
    )
    assert out["unchanged"] == 1


def test_bridge_v1_worker_does_not_keep_host_alive(tmp_path) -> None:
    import time

    started = time.monotonic()
    out = run_harness(tmp_path, "worker_v1")
    elapsed = time.monotonic() - started
    assert out["result_prefix"].startswith("terse-filtered:")
    # The worker's idle timeout is 60 s; a host kept alive by it would show it.
    assert elapsed < 30, elapsed


def test_bridge_worker_frame_boundary_matches_python_cap(tmp_path) -> None:
    fake = write_instrumented_python(tmp_path)
    writes = tmp_path / "writes.txt"
    out = run_harness(
        tmp_path,
        "oversize_boundary",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_WRITES_FILE": str(writes),
        },
    )
    assert out["low_accepted"] is True
    assert out["high_accepted"] is False
    # The accepted frame at the boundary is exactly the Python per-frame cap.
    assert out["max_frame"] == 8 * 1024 * 1024
    assert out["cap_minus_one"] is True
    assert out["cap"] is True
    assert out["cap_plus_one"] is False
    assert out["frames_at_boundary"] == [8 * 1024 * 1024 - 1, 8 * 1024 * 1024]
    assert out["rejected_writes"] == 2
    # Oversized variants are rejected locally: no frame reaches the child.
    for key in ("nine_mib", "multibyte", "escape_expansion"):
        assert out[key] is False, key
    assert out["nine_mib_writes"] == 0
    assert out["multibyte_writes"] == 0
    # Escaped quotes expand on the wire: only the exact serialized check sees it.
    assert out["escape_writes"] == 0
    assert out["command_unchanged"] is True
    assert out["command_writes"] == 0


def test_bridge_worker_oversized_first_call_starts_nothing(tmp_path) -> None:
    fake = write_instrumented_python(tmp_path)
    starts = tmp_path / "starts.txt"
    out = run_harness(
        tmp_path,
        "oversize_first",
        env_overrides={
            "TERSE_FAKE_PYTHON": str(fake),
            "TERSE_STARTS_FILE": str(starts),
        },
    )
    assert out["unchanged"] is True
    assert out["starts"] == 0
    assert out["elapsed_ms"] < 2000


def write_wrapper_python(tmp_path: Path) -> Path:
    wrapper = tmp_path / "wrapper-python"
    wrapper.write_text(
        '#!/bin/sh\necho "$$" >> "$TERSE_STARTS_FILE"\nexec "$TERSE_REAL_PYTHON" "$@"\n'
    )
    wrapper.chmod(0o755)
    return wrapper


@pytest.mark.parametrize("plugin", ["v1", "v2"])
@pytest.mark.parametrize("order", ["oversize_first", "normal_first"])
def test_bridge_real_worker_oversized_job_is_isolated(tmp_path, plugin: str, order: str) -> None:
    import re

    wrapper = write_wrapper_python(tmp_path)
    starts = tmp_path / "starts.txt"
    out = run_harness(
        tmp_path,
        "oversize_concurrent",
        env_overrides={
            "TERSE_WRAPPER": str(wrapper),
            "TERSE_REAL_PYTHON": sys.executable,
            "TERSE_STARTS_FILE": str(starts),
            "TERSE_PLUGIN": plugin,
            "TERSE_ORDER": order,
        },
    )
    assert out["warm_prefix"].startswith("terse-filtered:")
    assert out["big_unchanged"] is True
    assert out["normal_output"].startswith("terse-filtered:")
    ref = re.search(r"blob:[0-9a-f]{64}", out["normal_output"])
    assert ref is not None
    workspace = tmp_path / "ws"
    recovered = TerseService(workspace).recover(ref.group(0))
    assert recovered.status == "ok" and recovered.data == PYTEST_BIG.encode()
    # The child was never retired: same PID alive, no restart for the next job.
    assert out["starts"] == 1
    assert out["pid_alive"] is True
    assert out["after_prefix"].startswith("terse-filtered:")
    assert out["starts_after"] == 1
    assert_no_orphans(workspace)


# -- M14: end-to-end matrix (V1/V2 x oneshot/worker x legacy/adaptive) --------

MATRIX_LITERALS = (
    "1e-400",
    "1e400",
    "1.234567890123456789",
    "-0",
    "-0.000",
    "1.20E+003",
    "9007199254740993",
)


def _numeric_context() -> str:
    rows = [
        '    {   "n":    '
        + MATRIX_LITERALS[i % len(MATRIX_LITERALS)]
        + ',     "line":    '
        + str(i)
        + "     }"
        for i in range(160)
    ]
    return "[\n" + ",\n".join(rows) + "\n]"


@pytest.mark.parametrize("plugin", ["v1", "v2"])
@pytest.mark.parametrize("transport", ["oneshot", "worker"])
@pytest.mark.parametrize("adaptive", [False, True])
def test_bridge_end_to_end_matrix(tmp_path, plugin: str, transport: str, adaptive: bool) -> None:
    wrapper = write_wrapper_python(tmp_path)
    starts = tmp_path / "starts.txt"
    numeric = _numeric_context()
    out = run_harness(
        tmp_path,
        "matrix",
        env_overrides={
            "TERSE_WRAPPER": str(wrapper),
            "TERSE_REAL_PYTHON": sys.executable,
            "TERSE_STARTS_FILE": str(starts),
            "TERSE_PLUGIN": plugin,
            "TERSE_TRANSPORT": transport,
            "TERSE_ADAPTIVE": "1" if adaptive else "0",
            "TERSE_NUMERIC": numeric,
            "TERSE_NUMERIC_LITERALS": ",".join(MATRIX_LITERALS),
        },
    )
    assert out["normal_prefix"].startswith("terse-filtered:")
    assert out["normal_ref"]
    workspace = tmp_path / "ws"
    service = TerseService(workspace)
    recovered = service.recover(out["normal_ref"])
    assert recovered.status == "ok" and recovered.data == PYTEST_BIG.encode()
    if adaptive:
        assert out["numeric_unchanged"] is False
        assert out["numeric_literals"] is True
        assert out["numeric_ref"]
        numeric_recovered = service.recover(out["numeric_ref"])
        assert numeric_recovered.status == "ok" and numeric_recovered.data == numeric.encode()
    else:
        assert out["numeric_unchanged"] is True
    assert out["oversized_unchanged"] is True
    # The oversized request never reaches a worker child; one-shot has no queue.
    assert out["oversized_starts"] == (0 if transport == "worker" else 1)
    assert out["secret_unchanged"] is True
    assert out["starts"] == (1 if transport == "worker" else 4)
    if plugin == "v2" and transport == "worker":
        assert out["teardown"] is True
        assert_no_orphans(workspace)
