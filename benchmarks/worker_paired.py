#!/usr/bin/env python3
"""Paired, reproducible offline benchmark for the OpenCode bridge.

Runs the real TypeScript bridge under Bun against the real Python child
(one-shot ``terse filter-output`` vs the persistent ``terse worker``) on
identical inputs, alternating arm order. Cold start is reported separately
from warm sequential traffic and bursts. No model request is made and no
provider is contacted.

Measured through the bridge: per-request end-to-end latency (ms), process
starts (a logging wrapper counts every interpreter invocation), output bytes
(model-visible result), fallback rate (unchanged results on transformable
workloads), peak process-tree RSS and a sustained-run leak check.

Measured directly on the Python pipes with the same payloads: exact wire
bytes for both transports (stdin + stdout). These are kept separate from the
bridge timings on purpose.

Usage:
    uv run python benchmarks/worker_paired.py [--quick] [--json]
"""

from __future__ import annotations

import argparse
import json
import os
import platform
import random
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
SEED = 1234

HARNESS = r"""
const fs = await import("node:fs");
const bridge = (await import("./bridge/index.ts")).default;
const ws = process.argv[2];
const python = process.argv[3];
const transport = process.env.TERSE_BENCH_TRANSPORT;
const concurrency = Number(process.env.TERSE_BENCH_CONCURRENCY ?? "1");
const warmup = Number(process.env.TERSE_BENCH_WARMUP ?? "0");
const inputs = JSON.parse(fs.readFileSync(process.env.TERSE_BENCH_INPUT, "utf-8"));
const registered = [];
const ctx = {
  options: {
    enabled: true, pythonCommand: python, snapshotOriginal: true,
    timeoutMs: 15000, transport,
  },
  location: { directory: ws },
  tool: { hook: async (name, fn) => {
    registered.push({ name, fn });
    return { dispose: async () => {} };
  } },
  session: { hook: async () => ({ dispose: async () => {} }) },
};
const teardown = await bridge.setup(ctx);
const hook = registered.find((r) => r.name === "execute.after");
const latencies = [];
const changed = [];
const outputBytes = [];
let coldMs = null;
async function one(text) {
  const event = { status: "completed", tool: "bash", result: text };
  const t0 = performance.now();
  await hook.fn(event);
  const latency = performance.now() - t0;
  if (coldMs === null) coldMs = latency;
  latencies.push(latency);
  changed.push(event.result !== text);
  outputBytes.push(Buffer.byteLength(String(event.result), "utf-8"));
}
for (const text of inputs.slice(0, warmup)) await one(text);
latencies.length = 0; changed.length = 0; outputBytes.length = 0;
if (concurrency === 1) {
  for (const text of inputs.slice(warmup)) await one(text);
} else {
  const rest = inputs.slice(warmup);
  for (let i = 0; i < rest.length; i += concurrency) {
    await Promise.all(rest.slice(i, i + concurrency).map(one));
  }
}
console.log(JSON.stringify({ latencies, changed, outputBytes, coldMs }));
if (typeof teardown === "function") await teardown();
"""

WRAPPER = """#!/bin/sh
printf 'start\\n' >> "{log}"
exec "{python}" "$@"
"""


def _versions() -> dict[str, Any]:
    bun = shutil.which("bun")
    return {
        "terse_head": subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=REPO, capture_output=True, text=True
        ).stdout.strip(),
        "python": platform.python_version(),
        "uv": subprocess.run(["uv", "--version"], capture_output=True, text=True).stdout.split()[1]
        if shutil.which("uv")
        else "unavailable",
        "bun": subprocess.run([bun, "--version"], capture_output=True, text=True).stdout.strip()
        if bun
        else "unavailable",
        "host": f"{platform.system()}-{platform.machine()}",
        "seed": SEED,
    }


def workloads(ws: Path) -> dict[str, str]:
    """Deterministic inputs; no randomness beyond the recorded seed."""
    rng = random.Random(SEED)
    source = "\n".join(
        f"def helper_{i}(value: int) -> int:\n"
        f"    # comment {rng.randrange(100)}\n"
        f"    return value + {i}\n"
        for i in range(120)
    )
    nested = json.dumps(
        {"rows": [{"path": f"src/mod_{i}.py", "line": i, "ok": i % 3 == 0} for i in range(200)]},
        indent=2,
    )
    pytest_big = (
        "tests/test_pad.py .....\n" * 40
        + "FAILED tests/test_a.py::test_alloc - assert 112 == 128\n"
        + "E       assert 112 == 128\n"
        + "========================= 1 failed, 3 passed in 0.42s =========================\n"
    )
    rows = "\n".join(f"src/pkg/module_{i}.py:{i}: matched pattern in file" for i in range(200))
    return {
        "short_pass": "2 passed\n",
        "verbose_test_failure": pytest_big,
        "repetitive_rows": rows,
        "source_snippet": source,
        "nested_data": nested,
        "large_unicode": ("é" * 2000 + "\n") * 4 + pytest_big,
        "near_limit": ("x" * 1023 + "\n") * 3500,  # ~3.5 MiB, under the one-shot 4 MiB cap
    }


class _RssSampler(threading.Thread):
    """Sample the RSS of a process tree from /proc and its growth."""

    def __init__(self, root_pid: int) -> None:
        super().__init__(daemon=True)
        self.root_pid = root_pid
        self.peak_kb = 0
        self.samples: list[int] = []
        self._stopped = threading.Event()

    def _tree(self) -> list[int]:
        pids = [self.root_pid]
        seen = set(pids)
        changed = True
        while changed:
            changed = False
            for entry in os.listdir("/proc"):
                if not entry.isdigit():
                    continue
                pid = int(entry)
                if pid in seen:
                    continue
                try:
                    stat = Path(f"/proc/{pid}/stat").read_text()
                except OSError:
                    continue
                fields = stat.rsplit(")", 1)[-1].split()
                ppid = int(fields[1])
                if ppid in seen:
                    seen.add(pid)
                    pids.append(pid)
                    changed = True
        return pids

    def run(self) -> None:
        while not self._stopped.is_set():
            total = 0
            for pid in self._tree():
                try:
                    status = Path(f"/proc/{pid}/status").read_text()
                except OSError:
                    continue
                for line in status.splitlines():
                    if line.startswith("VmRSS:"):
                        total += int(line.split()[1])
            self.peak_kb = max(self.peak_kb, total)
            self.samples.append(total)
            time.sleep(0.02)

    def stop(self) -> int:
        self._stopped.set()
        self.join(timeout=2)
        return self.peak_kb

    def growth_kb(self) -> int:
        """Second-half median minus first-half median (leak signal)."""
        if len(self.samples) < 10:
            return 0
        half = len(self.samples) // 2
        first = sorted(self.samples[:half])[half // 2]
        second = sorted(self.samples[half:])[len(self.samples[half:]) // 2]
        return second - first


def _run_bridge(
    work: Path,
    ws: Path,
    python: str,
    transport: str,
    inputs: list[str],
    *,
    warmup: int,
    concurrency: int,
    wrapper_log: Path,
) -> dict[str, Any]:
    input_file = work / "inputs.json"
    input_file.write_text(json.dumps(inputs))
    wrapper = work / "python-wrapper.sh"
    wrapper.write_text(WRAPPER.format(log=wrapper_log, python=python))
    wrapper.chmod(0o755)
    wrapper_log.write_text("")
    env = {
        **os.environ,
        "TERSE_BENCH_TRANSPORT": transport,
        "TERSE_BENCH_CONCURRENCY": str(concurrency),
        "TERSE_BENCH_WARMUP": str(warmup),
        "TERSE_BENCH_INPUT": str(input_file),
    }
    bun = shutil.which("bun")
    proc = subprocess.Popen(
        [bun, str(work / "harness.ts"), str(ws), str(wrapper)],
        cwd=work,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        env=env,
        text=True,
    )
    sampler = _RssSampler(proc.pid)
    sampler.start()
    started = time.monotonic()
    stdout, stderr = proc.communicate(timeout=600)
    elapsed = time.monotonic() - started
    peak_kb = sampler.stop()
    if proc.returncode != 0:
        raise RuntimeError(f"bun harness failed: {stderr[-2000:]}")
    result = json.loads(stdout.strip().splitlines()[-1])
    result["process_starts"] = len(wrapper_log.read_text().splitlines())
    result["peak_rss_kb"] = peak_kb
    result["rss_growth_kb"] = sampler.growth_kb()
    result["wall_s"] = elapsed
    return result


def _percentile(values: list[float], fraction: float) -> float:
    if not values:
        return 0.0
    ordered = sorted(values)
    index = min(len(ordered) - 1, max(0, round(fraction * (len(ordered) - 1))))
    return ordered[index]


def _merge(runs: list[dict[str, Any]]) -> dict[str, Any]:
    merged: dict[str, Any] = {
        "latencies": [],
        "changed": [],
        "outputBytes": [],
        "colds": [],
        "process_starts": 0,
        "peak_rss_kb": 0,
        "wall_s": 0.0,
    }
    for run in runs:
        merged["latencies"].extend(run["latencies"])
        merged["changed"].extend(run["changed"])
        merged["outputBytes"].extend(run["outputBytes"])
        merged["colds"].append(run["coldMs"])
        merged["process_starts"] += run["process_starts"]
        merged["peak_rss_kb"] = max(merged["peak_rss_kb"], run["peak_rss_kb"])
        merged["wall_s"] += run["wall_s"]
    return merged


def _summarize(arm: dict[str, Any]) -> dict[str, Any]:
    latencies = arm["latencies"]
    total = len(latencies)
    changed = sum(1 for flag in arm["changed"] if flag)
    return {
        "requests": total,
        "p50_ms": round(_percentile(latencies, 0.50), 2),
        "p95_ms": round(_percentile(latencies, 0.95), 2),
        "cold_start_ms": round(_percentile(arm["colds"], 0.50), 2),
        "process_starts": arm["process_starts"],
        "output_bytes": sum(arm["outputBytes"]),
        "transformed": changed,
        "fallback_rate": round((total - changed) / total, 4) if total else 0.0,
        "peak_rss_kb": arm["peak_rss_kb"],
        "wall_s": round(arm["wall_s"], 2),
    }


def _measure_wire_bytes(ws: Path, python: str, payload: dict[str, Any]) -> dict[str, int]:
    """Exact stdin+stdout bytes for one request on each transport."""
    body = json.dumps(payload).encode()
    oneshot = subprocess.run(
        [python, "-m", "terse", "filter-output", "--workspace", str(ws)],
        input=body,
        capture_output=True,
        check=True,
    )
    oneshot_bytes = len(body) + len(oneshot.stdout)

    proc = subprocess.Popen(
        [python, "-m", "terse", "worker", "--workspace", str(ws)],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )
    assert proc.stdin is not None and proc.stdout is not None
    written = 0
    read = 0
    ready = proc.stdout.readline()
    read += len(ready)
    frame = (
        json.dumps(
            {"v": 1, "type": "request", "id": "bench-1", "op": "filter", "payload": payload}
        ).encode()
        + b"\n"
    )
    proc.stdin.write(frame)
    proc.stdin.flush()
    written += len(frame)
    reply = proc.stdout.readline()
    read += len(reply)
    shutdown = json.dumps({"v": 1, "type": "shutdown", "id": "bench-2"}).encode() + b"\n"
    proc.stdin.write(shutdown)
    proc.stdin.flush()
    written += len(shutdown)
    read += len(proc.stdout.readline())
    proc.wait(timeout=30)
    return {"oneshot": oneshot_bytes, "worker": written + read}


def _renderer_paired(ws: Path, python: str, data: dict[str, str]) -> dict[str, Any]:
    """Legacy vs adaptive through one fixed transport (one-shot CLI)."""
    results: dict[str, Any] = {}
    for name, text in data.items():
        results[name] = _render_one(ws, python, text)
    return results


def _render_one(ws: Path, python: str, text: str) -> dict[str, Any]:
    from terse.application import TerseService
    from terse.core.measurement import estimate_tokens

    payload = {
        "tool": "bash",
        "command": "cat report.json",
        "output": text,
        "status": "success",
        "exit_code": 0,
        "snapshot_original": True,
    }

    def run(adaptive: bool) -> dict[str, Any]:
        proc = subprocess.run(
            [python, "-m", "terse", "filter-output", "--workspace", str(ws)],
            input=json.dumps({**payload, "adaptive": adaptive}).encode(),
            capture_output=True,
            check=True,
        )
        reply = json.loads(proc.stdout)
        visible = str(reply.get("output") or text)
        exact_recovery = visible == text
        if reply.get("recover_ref"):
            result = TerseService(ws).recover(reply["recover_ref"])
            exact_recovery = result.status == "ok" and result.data == text.encode()
        return {
            "action": reply["action"],
            "model_visible_bytes": len(visible.encode()),
            "estimated_tokens": estimate_tokens(len(visible.encode())),
            "exact_recovery": exact_recovery,
        }

    legacy = run(False)
    adaptive = run(True)
    return {
        "legacy": legacy,
        "adaptive": adaptive,
        "byte_delta": adaptive["model_visible_bytes"] - legacy["model_visible_bytes"],
        "token_estimate_delta": adaptive["estimated_tokens"] - legacy["estimated_tokens"],
        "regression": adaptive["model_visible_bytes"] > legacy["model_visible_bytes"],
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--pairs", type=int, default=30)
    parser.add_argument("--quick", action="store_true")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)
    pairs = 5 if args.quick else args.pairs
    bun = shutil.which("bun")
    if bun is None:
        print("bun is required for the bridge benchmark", file=sys.stderr)
        return 2
    python = sys.executable
    report: dict[str, Any] = {
        "kind": "worker-paired-benchmark",
        "note": "offline; no model request; latency measured through the real TS bridge",
        "invocation": "uv run python benchmarks/worker_paired.py"
        + (f" --pairs {pairs}" if not args.quick else " --quick"),
        "versions": _versions(),
        "pairs": pairs,
        "workloads": {},
        "wire_bytes": {},
        "renderer_paired": {},
        "qualification": {},
    }
    with tempfile.TemporaryDirectory(prefix="terse-bench-") as raw_tmp:
        tmp = Path(raw_tmp)
        ws = tmp / "ws"
        ws.mkdir()
        (ws / "a.py").write_text("def f():\n    return 1\n")
        work = tmp / "bridge"
        (work / "bridge").mkdir(parents=True)
        shutil.copy(REPO / "bridges" / "opencode" / "index.ts", work / "bridge" / "index.ts")
        (work / "harness.ts").write_text(HARNESS)
        wrapper_log = tmp / "starts.log"

        data = workloads(ws)
        for name, text in data.items():
            if args.only and name != args.only:
                continue
            # Near-limit and Unicode payloads are heavy per request; fewer
            # repetitions keep the full 30-pair run feasible.
            requests_per_run = {"near_limit": 3, "large_unicode": 10}.get(name, 20)
            burst_requests = 8 if name == "near_limit" else 40
            inputs = [text] * requests_per_run
            arms: dict[str, list[dict[str, Any]]] = {"oneshot": [], "worker": []}
            for pair in range(pairs):
                order = ["oneshot", "worker"] if pair % 2 == 0 else ["worker", "oneshot"]
                for transport in order:
                    arms[transport].append(
                        _run_bridge(
                            work,
                            ws,
                            python,
                            transport,
                            inputs,
                            warmup=1,
                            concurrency=1,
                            wrapper_log=wrapper_log,
                        )
                    )
            summary = {arm: _summarize(_merge(merged)) for arm, merged in arms.items()}
            # Bursts: 8 concurrent requests per group.
            burst = {
                transport: _summarize(
                    _merge(
                        [
                            _run_bridge(
                                work,
                                ws,
                                python,
                                transport,
                                [text] * burst_requests,
                                warmup=8 if burst_requests >= 40 else 1,
                                concurrency=8,
                                wrapper_log=wrapper_log,
                            )
                        ]
                    )
                )
                for transport in ("oneshot", "worker")
            }
            report["workloads"][name] = {"sequential": summary, "burst": burst}
            payload = {
                "tool": "bash",
                "command": "pytest -v",
                "output": text,
                "status": "success",
                "exit_code": 0,
                "snapshot_original": True,
            }
            report["wire_bytes"][name] = _measure_wire_bytes(ws, python, payload)

        report["renderer_paired"] = _renderer_paired(ws, python, data)

        # Sustained-run leak check: long warm worker run, RSS growth bounded.
        leak = _run_bridge(
            work,
            ws,
            python,
            "worker",
            [data["verbose_test_failure"]] * 200,
            warmup=0,
            concurrency=1,
            wrapper_log=wrapper_log,
        )
        report["sustained_run"] = {
            "requests": len(leak["latencies"]),
            "process_starts": leak["process_starts"],
            "peak_rss_kb": leak["peak_rss_kb"],
            "rss_growth_kb": leak["rss_growth_kb"],
            "p50_ms": round(_percentile(leak["latencies"], 0.50), 2),
            "p95_ms": round(_percentile(leak["latencies"], 0.95), 2),
        }

    # Qualification: promotable defaults only with evidence; never enable here.
    reasons: list[str] = []
    warm_latency_improved = 0
    p95_regressions = 0
    for name, entry in report["workloads"].items():
        seq = entry["sequential"]
        if seq["worker"]["p50_ms"] < seq["oneshot"]["p50_ms"]:
            warm_latency_improved += 1
        if seq["worker"]["p95_ms"] > seq["oneshot"]["p95_ms"] * 1.25:
            p95_regressions += 1
        if seq["worker"]["fallback_rate"] > seq["oneshot"]["fallback_rate"] + 0.05:
            reasons.append(f"{name}: worker fallback rate higher than one-shot")
    if warm_latency_improved == 0:
        reasons.append("no warm p50 latency improvement")
    if p95_regressions:
        reasons.append(f"material p95 regression on {p95_regressions} workload(s)")
    starts = report["sustained_run"]["process_starts"]
    if starts > 2:
        reasons.append(f"{starts} worker process starts during a sustained run")
    if report["sustained_run"]["rss_growth_kb"] > 30_000:
        reasons.append(
            f"RSS grew {report['sustained_run']['rss_growth_kb']} KiB during a sustained run"
        )
    report["qualification"] = {
        "worker": "qualified" if not reasons else "unqualified",
        "adaptive": "unqualified: opt-in until task-quality evidence exists",
        "reasons": reasons,
        "defaults_changed": False,
    }

    text = json.dumps(report, indent=2, sort_keys=True)
    if args.json:
        print(text)
    else:
        print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
