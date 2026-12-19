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

Performance is sequential and evidence-driven: a policy declares the error
and cost budgets, and a cell stops when its interval resolves it or the
budget is exhausted. There is no universal pair count.

Usage:
    uv run python benchmarks/worker_paired.py [--mode plan|smoke|qualify] [--json]
    uv run python benchmarks/worker_paired.py --pairs N --json   # diagnostic only
"""

from __future__ import annotations

import argparse
import bisect
import functools
import hashlib
import inspect
import itertools
import json
import math
import os
import platform
import random
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
SEED = 1234

HARNESS = r"""
const fs = await import("node:fs");
const crypto = await import("node:crypto");
const bridgeModule = await import("./bridge/index.ts");
const bridge = bridgeModule.default;
const ws = process.argv[2];
const python = process.argv[3];
const transport = process.env.TERSE_BENCH_TRANSPORT;
const concurrency = Number(process.env.TERSE_BENCH_CONCURRENCY ?? "1");
const warmup = Number(process.env.TERSE_BENCH_WARMUP ?? "0");
const adaptive = process.env.TERSE_BENCH_ADAPTIVE === "1";
const probe = process.env.TERSE_BENCH_PROBE === "1";
const hookName = process.env.TERSE_BENCH_HOOK ?? "execute.after";
const inputs = JSON.parse(fs.readFileSync(process.env.TERSE_BENCH_INPUT, "utf-8"));
const meta = {
  run: process.env.TERSE_BENCH_RUN,
  phase: process.env.TERSE_BENCH_PHASE,
  workload: process.env.TERSE_BENCH_WORKLOAD,
  trial: Number(process.env.TERSE_BENCH_TRIAL ?? "-1"),
  hook: hookName,
  transport,
  renderer: adaptive ? "adaptive" : "legacy",
};
const digest = (text) => crypto.createHash("sha256").update(text, "utf-8").digest("hex");
const options = {
  enabled: true, pythonCommand: python, snapshotOriginal: true,
  timeoutMs: 15000, transport, adaptiveRendering: adaptive,
};
const registered = [];
const ctx = {
  options,
  location: { directory: ws },
  tool: { hook: async (name, fn) => {
    registered.push({ name, fn });
    return { dispose: async () => {} };
  } },
  session: { hook: async () => ({ dispose: async () => {} }) },
};
let dispatch;
let teardown;
if (hookName === "tool.execute.after") {
  // V1: the named plugin function returns the hook map; the hook receives
  // (input, output) and replaces output.output.
  const v1 = await bridgeModule.TerseOpenCodePlugin({ directory: ws }, options);
  dispatch = async (event) => {
    const output = {
      output: event.result,
      metadata: { exitCode: event.status === "error" ? 1 : 0 },
    };
    await v1["tool.execute.after"]({ tool: "bash", args: { command: "bench" } }, output);
    event.result = output.output;
  };
} else {
  teardown = await bridge.setup(ctx);
  const hook = registered.find((r) => r.name === hookName);
  if (!hook) throw new Error("bridge did not register " + hookName);
  dispatch = (event) => hook.fn(event);
}
const records = [];
let ordinal = 0;
async function one(text, warmupFlag, probeFlag) {
  // Key and record are created before dispatch; completion order never
  // determines which request a measurement belongs to.
  const record = {
    ...meta, ordinal: ordinal++, warmup: warmupFlag, probe: probeFlag,
    inputSha256: digest(text), inputBytes: Buffer.byteLength(text, "utf-8"),
    startedAt: performance.now(), outcome: "pending",
  };
  records.push(record);
  const event = { status: "completed", tool: "bash", result: text };
  try {
    await dispatch(event);
    record.outcome = "success";
  } catch (error) {
    record.outcome = "error";
    record.error = String(error && error.message ? error.message : error).slice(0, 200);
  }
  record.latencyMs = performance.now() - record.startedAt;
  const output = String(event.result);
  record.outputSha256 = digest(output);
  record.outputBytes = Buffer.byteLength(output, "utf-8");
  record.changed = output !== text;
  const inputRefs = new Set(text.match(/blob:[0-9a-f]{64}/g) || []);
  const outputRefs = [...new Set(output.match(/blob:[0-9a-f]{64}/g) || [])];
  record.preexistingBlobCandidates = [...inputRefs];
  record.blobCandidates = outputRefs.filter((ref) => !inputRefs.has(ref));
  // The actual model-visible text travels transiently so the verifier can
  // judge meaning; the Python side pops it before any report is written.
  if (record.changed) record.visibleText = output;
}
const body = probe ? inputs.slice(0, -1) : inputs;
for (const text of body.slice(0, warmup)) await one(text, true, false);
const rest = body.slice(warmup);
if (concurrency === 1) {
  for (const text of rest) await one(text, false, false);
} else {
  for (let i = 0; i < rest.length; i += concurrency) {
    await Promise.all(rest.slice(i, i + concurrency).map((text) => one(text, false, false)));
  }
}
if (probe) await one(inputs[inputs.length - 1], false, true);
console.log(JSON.stringify({ records }));
if (typeof teardown === "function") await teardown();
"""

WRAPPER = """#!/bin/sh
printf 'start\\n' >> "{log}"
exec "{python}" "$@"
"""


# Canonical identity scope: measured code, tests and build configuration only.
# Generated audit output is excluded explicitly so a run never hashes its own
# evidence (no self-referential digest).
TREE_SCOPE = ("src", "benchmarks", "bridges", "tests", "pyproject.toml", "uv.lock")
ORACLE_VERSION = "worker-paired-oracle-v2"
VERSION_FIELDS = (
    "terse_head",
    "diff_digest",
    "python",
    "uv",
    "bun",
    "host",
    "cpu",
    "seed",
    "oracle",
)


def _git_output(*args: str) -> bytes | None:
    try:
        result = subprocess.run(["git", *args], cwd=REPO, capture_output=True)
    except OSError:
        return None
    return result.stdout if result.returncode == 0 else None


def _tree_identity() -> tuple[str, str] | None:
    """(HEAD, canonical digest of the diff and every untracked file in scope)."""
    head = _git_output("rev-parse", "HEAD")
    diff = _git_output("diff", "HEAD", "--", *TREE_SCOPE)
    status = _git_output("status", "--porcelain", "-uall", "-z", "--", *TREE_SCOPE)
    if head is None or diff is None or status is None:
        return None
    h = hashlib.sha256(diff + status)
    for entry in status.split(b"\0"):
        if len(entry) <= 3 or entry[:2] != b"??":
            continue
        rel = os.fsdecode(entry[3:])
        path = REPO / rel
        h.update(b"untracked\0")
        h.update(rel.encode())
        h.update(b"\0")
        if path.is_symlink():
            h.update(b"symlink\0")
            h.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            h.update(path.read_bytes())
        else:
            h.update(b"non-file\0")
        h.update(b"\0")
    return head.decode().strip(), h.hexdigest()


def _command_version(executable: str | None, *, split_index: int | None = None) -> str:
    if not executable:
        return "unavailable"
    try:
        proc = subprocess.run([executable, "--version"], capture_output=True, text=True)
    except OSError:
        return "unavailable"
    if proc.returncode != 0:
        return "unavailable"
    output = proc.stdout.strip()
    if not output:
        return "unavailable"
    if split_index is None:
        return output
    parts = output.split()
    if split_index >= len(parts):
        return "unavailable"
    return parts[split_index]


def _runtime_versions() -> dict[str, Any]:
    uv = shutil.which("uv")
    bun = shutil.which("bun")
    return {
        "python": platform.python_version(),
        "uv": _command_version(uv, split_index=1),
        "bun": _command_version(bun),
        "host": f"{platform.system()}-{platform.machine()}",
        "cpu": platform.processor() or platform.machine(),
    }


def _versions() -> dict[str, Any]:
    identity = _tree_identity()
    head, digest = identity if identity is not None else ("", hashlib.sha256(b"").hexdigest())
    return {
        "terse_head": head,
        "diff_digest": digest,
        **_runtime_versions(),
        "seed": SEED,
        "oracle": ORACLE_VERSION,
    }


def _trusted_versions() -> dict[str, Any] | None:
    """The independently established context a fresh report must match.

    It is computed from the checkout and the running environment, never from
    a submitted report. None means the context itself is unavailable.
    """
    identity = _tree_identity()
    if identity is None:
        return None
    head, digest = identity
    return {
        "terse_head": head,
        "diff_digest": digest,
        **_runtime_versions(),
        "seed": SEED,
        "oracle": ORACLE_VERSION,
    }


_ENVIRONMENT_KEYS = ("LC_ALL", "LANG", "TZ")


@functools.cache
def _file_group_digest(*paths: str) -> str | None:
    """Content digest of every tracked and untracked file under the paths."""
    tracked = _git_output("ls-files", "-z", "--", *paths)
    untracked = _git_output("ls-files", "-z", "--others", "--exclude-standard", "--", *paths)
    if tracked is None or untracked is None:
        return None
    digest = hashlib.sha256()
    for raw in sorted(set(filter(None, (tracked + untracked).split(b"\0")))):
        relative = os.fsdecode(raw)
        path = REPO / relative
        digest.update(relative.encode())
        digest.update(b"\0")
        if path.is_symlink():
            digest.update(b"symlink\0")
            digest.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            digest.update(path.read_bytes())
        else:
            digest.update(b"missing\0")
        digest.update(b"\0")
    return digest.hexdigest()


@functools.cache
def _fixture_digest() -> str:
    """The workload generator and its seed are part of the evidence identity."""
    digest = hashlib.sha256()
    digest.update(inspect.getsource(workloads).encode())
    digest.update(str(SEED).encode())
    return digest.hexdigest()


@functools.cache
def _environment_digest() -> str:
    observed = {
        key: value
        for key, value in sorted(os.environ.items())
        if key.startswith("TERSE_") or key in _ENVIRONMENT_KEYS
    }
    return hashlib.sha256(json.dumps(observed, sort_keys=True).encode()).hexdigest()


@functools.cache
def _configuration_digest() -> str:
    declared = {
        "transport_default": "oneshot",
        "adaptive_default": False,
        "warmup_per_run": 1,
        "sequential_concurrency": 1,
        "burst_concurrency": 8,
        "seed": SEED,
        "oracle": ORACLE_VERSION,
        "workloads": list(REQUIRED_WORKLOADS),
    }
    return hashlib.sha256(json.dumps(declared, sort_keys=True).encode()).hexdigest()


@functools.cache
def _runtime_digest() -> str:
    runtime = _runtime_versions()
    return hashlib.sha256(json.dumps(runtime, sort_keys=True).encode()).hexdigest()


def _dependency_identity(policy: dict[str, Any] | None = None) -> dict[str, str]:
    """Every dependency a performance cell can be invalidated by."""
    return {
        "source": _file_group_digest("src") or "unavailable",
        "tests": _file_group_digest("tests") or "unavailable",
        "bridge": _file_group_digest("bridges") or "unavailable",
        "fixtures": _fixture_digest(),
        "runtime": _runtime_digest(),
        "environment": _environment_digest(),
        "workloads": hashlib.sha256(
            json.dumps(list(REQUIRED_WORKLOADS), sort_keys=True).encode()
        ).hexdigest(),
        "oracle": ORACLE_VERSION,
        "configuration": _configuration_digest(),
        "policy": policy_digest(policy) if policy is not None else "none",
    }


def _cell_dependencies(workload: str, policy: dict[str, Any] | None) -> dict[str, str]:
    dependencies = _dependency_identity(policy)
    dependencies["workloads"] = hashlib.sha256(
        json.dumps([workload, _fixture_digest()], sort_keys=True).encode()
    ).hexdigest()
    return dependencies


def _dependency_problems(declared: Any, policy: dict[str, Any] | None) -> list[str]:
    """A recorded identity must still match the checkout before it is used."""
    if not isinstance(declared, dict):
        return ["evidence dependency identity is missing"]
    current = _dependency_identity(policy)
    return [
        f"dependency {key} changed since the evidence was recorded"
        for key in DEPENDENCY_KEYS
        if declared.get(key) != current.get(key)
    ]


def _declared_dependencies(
    dependencies: Any, invalidation_keys: list[str]
) -> dict[str, str] | None:
    if not isinstance(dependencies, dict):
        return None
    declared: dict[str, str] = {}
    for key in invalidation_keys:
        value = dependencies.get(key)
        if not isinstance(value, str) or not value:
            return None
        declared[key] = value
    return declared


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
    literals = (
        "1e-400",
        "1e400",
        "1.234567890123456789",
        "-0",
        "-0.000",
        "1.20E+003",
        "9007199254740993",
    )
    precision = (
        "[\n"
        + ",\n".join(
            '    {   "n":    '
            + literals[i % len(literals)]
            + ',     "line":    '
            + str(i)
            + "     }"
            for i in range(160)
        )
        + "\n]"
    )
    return {
        "short_pass": "2 passed\n",
        "verbose_test_failure": pytest_big,
        "repetitive_rows": rows,
        "source_snippet": source,
        "nested_data": nested,
        "precision_json": precision,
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


_RUN_SEQ = itertools.count()

# Fixture manifest: which workloads are designed to be reducible per renderer.
# Measured behavior never defines intent; a mismatch is reported instead.
REDUCIBLE = {
    "legacy": frozenset({"verbose_test_failure", "large_unicode"}),
    "adaptive": frozenset(
        {"verbose_test_failure", "large_unicode", "nested_data", "precision_json"}
    ),
}


def _intended_action(workload: str, renderer: str) -> str:
    return "transform" if workload in REDUCIBLE[renderer] else "pass"


_REQUIRED_KEY_FIELDS = (
    "run",
    "phase",
    "workload",
    "trial",
    "hook",
    "transport",
    "renderer",
    "ordinal",
)


def _record_key(record: dict[str, Any]) -> tuple[Any, ...]:
    missing = [field for field in _REQUIRED_KEY_FIELDS if field not in record]
    if missing:
        raise KeyError(f"record missing key fields: {missing}")
    return tuple(record[field] for field in _REQUIRED_KEY_FIELDS)


def _key_label(key: tuple[Any, ...]) -> str:
    _run, phase, workload, trial, _hook, transport, renderer, ordinal = key
    return f"{workload}/{phase}/{transport}/{renderer}/trial{trial}/#{ordinal}"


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
    adaptive: bool = False,
    phase: str = "sequential",
    workload: str = "",
    trial: int = 0,
    probe: bool = False,
    hook: str = "execute.after",
    timeout: float | None = None,
) -> dict[str, Any]:
    input_file = work / "inputs.json"
    input_file.write_text(json.dumps(inputs))
    wrapper = work / "python-wrapper.sh"
    wrapper.write_text(WRAPPER.format(log=wrapper_log, python=python))
    wrapper.chmod(0o755)
    wrapper_log.write_text("")
    run_id = f"run-{next(_RUN_SEQ):04d}"
    env = {
        **os.environ,
        "TERSE_BENCH_TRANSPORT": transport,
        "TERSE_BENCH_CONCURRENCY": str(concurrency),
        "TERSE_BENCH_WARMUP": str(warmup),
        "TERSE_BENCH_INPUT": str(input_file),
        "TERSE_BENCH_ADAPTIVE": "1" if adaptive else "0",
        "TERSE_BENCH_PROBE": "1" if probe else "0",
        "TERSE_BENCH_RUN": run_id,
        "TERSE_BENCH_PHASE": phase,
        "TERSE_BENCH_WORKLOAD": workload,
        "TERSE_BENCH_TRIAL": str(trial),
        "TERSE_BENCH_HOOK": hook,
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
    try:
        stdout, stderr = proc.communicate(timeout=timeout or 600)
    except subprocess.TimeoutExpired:
        # Terminate the owned child tree, retain the partial output and let
        # the caller stop; there is no automatic retry.
        proc.kill()
        stdout, stderr = proc.communicate()
        sampler.stop()
        raise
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
        "records": [],
        "colds": [],
        "process_starts": 0,
        "peak_rss_kb": 0,
        "wall_s": 0.0,
    }
    for run in runs:
        records = run["records"]
        merged["records"].extend(records)
        merged["colds"].append(records[0]["latencyMs"] if records else 0.0)
        merged["process_starts"] += run["process_starts"]
        merged["peak_rss_kb"] = max(merged["peak_rss_kb"], run["peak_rss_kb"])
        merged["wall_s"] += run["wall_s"]
    return merged


_MARKER_LINE = re.compile(
    r"^terse-filtered:"
    r"|^\[terse-"
    r"|Original authorized output:"
    r"|retained version="
    r"|exact original retained"
)
_TOKEN = re.compile(r"[A-Za-z0-9_./:=+<>-]+")


def _strip_markers(text: str, refs: list[str]) -> str:
    """Remove only marker lines, never content that merely mentions a ref."""
    kept = []
    for line in text.splitlines():
        if _MARKER_LINE.search(line):
            continue
        if line.strip() in refs:
            continue
        kept.append(line)
    return "\n".join(kept)


@dataclass(frozen=True)
class _Literal:
    """One JSON number literal, kept as text with its grammar category."""

    lexeme: str
    category: str  # "int" | "float"


class _Object:
    """A JSON object as ordered pairs: order and multiplicity stay visible."""

    __slots__ = ("pairs",)

    def __init__(self, pairs: list[tuple[str, object]]) -> None:
        seen: set[str] = set()
        for key, _value in pairs:
            if key in seen:
                raise ValueError(f"duplicate key {key!r}")
            seen.add(key)
        self.pairs = tuple(pairs)


def _reject_constant(name: str) -> None:
    raise ValueError(f"non-finite constant {name}")


_TYPED_DECODER = json.JSONDecoder(
    parse_int=lambda text: _Literal(text, "int"),
    parse_float=lambda text: _Literal(text, "float"),
    parse_constant=_reject_constant,
    object_pairs_hook=_Object,
)


def _typed_json(text: str) -> object:
    value, end = _TYPED_DECODER.raw_decode(text.lstrip())
    if text.lstrip()[end:].strip():
        raise ValueError("trailing content")
    return value


def _typed_equal(left: object, right: object) -> bool:
    if isinstance(left, _Literal) or isinstance(right, _Literal):
        return (
            isinstance(left, _Literal)
            and isinstance(right, _Literal)
            and left.category == right.category
            and left.lexeme == right.lexeme
        )
    if isinstance(left, _Object) and isinstance(right, _Object):
        return len(left.pairs) == len(right.pairs) and all(
            lk == rk and _typed_equal(lv, rv)
            for (lk, lv), (rk, rv) in zip(left.pairs, right.pairs, strict=True)
        )
    if isinstance(left, list) and isinstance(right, list):
        return len(left) == len(right) and all(
            _typed_equal(a, b) for a, b in zip(left, right, strict=True)
        )
    if isinstance(left, _Object) or isinstance(right, _Object):
        return False
    if type(left) is not type(right):  # bool is not int; str is not a number
        return False
    return left == right


# Decisive evidence is derived from the original bytes, never from a label:
# the same verifier must judge a request whatever workload name it carries.
_FAILED_LINE = re.compile(r"^FAILED (\S+)(?: - (.*))?$", re.MULTILINE)
_ERROR_LINE = re.compile(r"^E\s+(.+)$", re.MULTILINE)
_COUNT_LINE = re.compile(r"(\d+) (failed|passed|errors?)")


def _pytest_evidence(source: str, visible: str) -> bool:
    for name, detail in _FAILED_LINE.findall(source):
        if name not in visible:
            return False
        if detail and detail.strip() and detail.strip() not in visible:
            return False
    for detail in _ERROR_LINE.findall(source):
        if detail.strip() and detail.strip() not in visible:
            return False
    for number, kind in _COUNT_LINE.findall(source):
        if kind.startswith("fail") and f"{number} {kind}" not in visible:
            return False
    return True


_SOURCE_HEADER = re.compile(r"^terse-filtered: [^\n]*$")
_SOURCE_OMISSION = re.compile(
    r"^(?P<indent>[ \t]*)\.\.\. \[L(?P<start>\d+)-L(?P<end>\d+): (?P<count>\d+) "
    r"(?P<kind>lines?|comment/blank lines?|similar functions \([^)\n]*\)) omitted\]$"
)


def _indent_width(line: str) -> int:
    prefix = line[: len(line) - len(line.lstrip())]
    return len(prefix.expandtabs(4))


def _source_evidence(source: str, visible: str) -> bool:
    """Ordered, verbatim binding of every source line to the visible text.

    A line may only be absent when a documented omission marker names the
    exact next source range, its independently recomputed eligible count and
    a legal indentation. A bare count, arbitrary marker-like text, an
    overlapping or overflowing range, or the loss of every visible anchor is
    rejected.
    """
    source_lines = source.splitlines()
    total = len(source_lines)
    if total == 0:
        return not visible.strip()
    expected = 1  # next expected 1-based source line
    anchors = 0
    header_seen = False
    for number, raw in enumerate(visible.splitlines()):
        line = raw.rstrip("\r")
        if not line.strip():
            continue
        if _SOURCE_HEADER.match(line):
            if header_seen or number != 0:
                return False
            header_seen = True
            continue
        if expected <= total and line == source_lines[expected - 1]:
            expected += 1
            anchors += 1
            continue
        marker = _SOURCE_OMISSION.match(line)
        if marker is None:
            return False
        start = int(marker.group("start"))
        end = int(marker.group("end"))
        count = int(marker.group("count"))
        if start != expected or start < 1 or end < start or end > total or count <= 0:
            return False
        span = source_lines[start - 1 : end]
        kind = marker.group("kind")
        if kind.startswith("comment/blank"):
            eligible = sum(1 for item in span if not item.strip() or item.lstrip().startswith("#"))
            if eligible != len(span) or count != eligible:
                return False
        elif kind.startswith("similar functions"):
            eligible = sum(1 for item in span if re.match(r"^[ \t]*(?:async )?def ", item))
            if count != eligible:
                return False
        else:
            if count != len(span):
                return False
            # A body fold must sit below an already visible line: omitting
            # from the first line, or a line that is not deeper than the last
            # visible one, is not an eligible body reduction.
            if start == 1:
                return False
            previous = source_lines[start - 2]
            if any(
                item.strip() and _indent_width(item) <= _indent_width(previous) for item in span
            ):
                return False
        marker_indent = _indent_width(marker.group("indent"))
        first = next((item for item in span if item.strip()), "")
        first_indent = _indent_width(first)
        if kind.startswith("line"):
            if not (marker_indent == first_indent or (marker_indent == 4 and first_indent >= 4)):
                return False
        elif marker_indent > first_indent:
            return False
        expected = end + 1
    return expected == total + 1 and anchors > 0


def _paths_evidence(source: str, visible: str) -> bool:
    paths = re.findall(r"src/pkg/module_\d+\.py", source)
    return all(path in visible for path in paths)


def _fixture_kind(source: str) -> str:
    stripped = source.lstrip()
    if stripped.startswith(("{", "[")):
        try:
            _typed_json(source)
        except ValueError:
            pass
        else:
            return "json"
    if _FAILED_LINE.search(source) and _ERROR_LINE.search(source):
        return "pytest"
    if re.search(r"def helper_\d+\(", source):
        return "source"
    if re.search(r"src/pkg/module_\d+\.py", source):
        return "paths"
    return "text"


def _meaning_ok(_workload: str, original: bytes | None, output: str, refs: list[str]) -> bool:
    """Independent check of the reduced text, classified from its content."""
    if original is None:
        return False
    visible = _strip_markers(output, refs)
    if not visible.strip():
        return False
    source = original.decode("utf-8", "replace")
    kind = _fixture_kind(source)
    if kind == "json":
        try:
            return _typed_equal(_typed_json(source), _typed_json(visible))
        except ValueError:
            return False
    if kind == "pytest":
        return _pytest_evidence(source, visible)
    if kind == "source":
        return _source_evidence(source, visible)
    if kind == "paths":
        return _paths_evidence(source, visible)
    tokens = _TOKEN.findall(visible)
    source_tokens = _TOKEN.findall(source)
    position = 0
    for token in tokens:
        while position < len(source_tokens) and source_tokens[position] != token:
            position += 1
        if position == len(source_tokens):
            return False
        position += 1
    return True


def _verify_requests(
    records: list[dict[str, Any]],
    originals: dict[tuple[Any, ...], bytes],
    intended: Callable[[dict[str, Any]], str],
    recover: Callable[[str], bytes | None],
    cache: dict[str, bytes | None] | None = None,
) -> None:
    """Attach per-request verdicts; mutate records, never persist payloads."""
    verified: dict[str, bytes | None] = {} if cache is None else cache
    for record in records:
        key = _record_key(record)
        record["keyLabel"] = _key_label(key)
        record["intended"] = intended(record)
        original = originals.get(key)
        if original is None:
            record["missing_original"] = True
        if record.get("outcome") != "success":
            record["visible_meaning_ok"] = False
            record["visible_meaning_status"] = "UNPROVEN"
            record["visible_meaning_reason"] = f"outcome:{record.get('outcome')}"
        elif record.get("changed"):
            candidates = list(record.get("blobCandidates") or [])
            resolved: list[tuple[str, bytes]] = []
            for ref in candidates:
                if ref not in verified:
                    verified[ref] = recover(ref)
                data = verified[ref]
                if data is not None:
                    resolved.append((ref, data))
            if not candidates:
                record["recovery_ok"] = False
                record["recovery_reason"] = "missing-marker"
            elif not resolved:
                record["recovery_ok"] = False
                record["recovery_reason"] = "unrecoverable-marker"
            elif len(resolved) > 1:
                record["recovery_ok"] = False
                record["recovery_reason"] = "ambiguous-marker"
            elif original is not None and resolved[0][1] != original:
                record["recovery_ok"] = False
                record["recovery_reason"] = "wrong-original"
            else:
                record["recovery_ok"] = True
            visible = record.pop("visibleText", None)
            if visible is None:
                # Absence is UNPROVEN: it never counts as a pass.
                record["visible_meaning_ok"] = False
                record["visible_meaning_status"] = "UNPROVEN"
                record["visible_meaning_reason"] = "missing-visible-text"
            else:
                ok = _meaning_ok(record.get("workload", ""), original, visible, candidates)
                record["visible_meaning_ok"] = ok
                record["visible_meaning_status"] = "PASS" if ok else "FAIL"
                if not ok:
                    record["visible_meaning_reason"] = "mismatch"
        else:
            record["recovery_ok"] = None
            # Pass-through is proven against the parent's own digest of the
            # original bytes, never against the harness's self-reported one.
            if original is None:
                ok = False
            else:
                expected = hashlib.sha256(original).hexdigest()
                ok = (
                    record.get("inputSha256") == expected and record.get("outputSha256") == expected
                )
            record["visible_meaning_ok"] = ok
            record["visible_meaning_status"] = "PASS" if ok else "FAIL"
            if not ok:
                record["visible_meaning_reason"] = "digest-mismatch"
        record.pop("visibleText", None)
        if record["intended"] == "transform" and not record.get("changed"):
            record["unexpected_fallback"] = True
        if record["intended"] == "pass" and record.get("changed"):
            record["unexpected_transform"] = True


def _verify_run(
    ws: Path,
    run: dict[str, Any],
    inputs: list[str],
    intended: Callable[[dict[str, Any]], str],
    recover: Callable[[str], bytes | None] | None = None,
    cache: dict[str, bytes | None] | None = None,
) -> None:
    originals: dict[tuple[Any, ...], bytes] = {}
    for record in run["records"]:
        if record.get("probe"):
            original = inputs[-1]
        else:
            index = record["ordinal"]
            if index >= len(inputs):
                raise IndexError(f"record ordinal {index} outside the input manifest")
            original = inputs[index]
        originals[_record_key(record)] = original.encode()
    if recover is None:
        from terse.application import TerseService

        service = TerseService(ws)

        def recover(ref: str) -> bytes | None:
            result = service.recover(ref)
            return result.data if result.status == "ok" else None

    _verify_requests(run["records"], originals, intended, recover, cache)


def _aggregate_verdicts(records: list[dict[str, Any]]) -> dict[str, Any]:
    counter = Counter(_record_key(record) for record in records)
    changed = [record for record in records if record.get("changed")]
    recovery_failed = [
        _key_label(_record_key(record)) + ":" + record.get("recovery_reason", "failed")
        for record in changed
        if not record.get("recovery_ok")
    ]
    return {
        "unique_keys": len(counter),
        "duplicate_keys": sorted(_key_label(key) for key, count in counter.items() if count > 1),
        "missing_originals": sorted(
            _key_label(_record_key(record)) for record in records if record.get("missing_original")
        ),
        "outcomes": {
            "success": sum(1 for record in records if record.get("outcome") == "success"),
            "error": sum(1 for record in records if record.get("outcome") != "success"),
        },
        "recovery_checked": len(changed),
        "recovery_verified": sum(1 for record in changed if record.get("recovery_ok")),
        "recovery_failed": recovery_failed,
        "visible_meaning_failed": [
            _key_label(_record_key(record)) + ":" + record.get("visible_meaning_reason", "mismatch")
            for record in records
            if record.get("visible_meaning_status") == "FAIL"
        ],
        "visible_meaning_unproven": [
            _key_label(_record_key(record)) + ":" + record.get("visible_meaning_reason", "absent")
            for record in records
            if record.get("visible_meaning_status") == "UNPROVEN"
        ],
        "unexpected_fallbacks": [
            _key_label(_record_key(record))
            for record in records
            if record.get("unexpected_fallback")
        ],
        "unexpected_transforms": [
            _key_label(_record_key(record))
            for record in records
            if record.get("unexpected_transform")
        ],
        "unexpected_fallback": any(record.get("unexpected_fallback") for record in records),
        "probes": sum(1 for record in records if record.get("probe")),
        "probes_ok": sum(
            1
            for record in records
            if record.get("probe")
            and record.get("changed")
            and record.get("outcome") == "success"
            and record.get("recovery_ok")
            and record.get("visible_meaning_ok")
        ),
        "transforms_expected": sum(
            1 for record in records if record.get("intended") == "transform"
        ),
        "transforms_verified": sum(
            1
            for record in records
            if record.get("intended") == "transform"
            and record.get("changed")
            and record.get("recovery_ok")
            and record.get("visible_meaning_ok")
        ),
        "recover_refs": sorted(
            {ref for record in changed for ref in record.get("blobCandidates", [])}
        ),
    }


def _summarize(arm: dict[str, Any]) -> dict[str, Any]:
    records = [record for record in arm["records"] if not record.get("warmup")]
    latencies = [record["latencyMs"] for record in records]
    total = len(records)
    changed = sum(1 for record in records if record.get("changed"))
    output_bytes = sum(record.get("outputBytes", 0) for record in records)
    summary = {
        "requests": total,
        "p50_ms": round(_percentile(latencies, 0.50), 2),
        "p95_ms": round(_percentile(latencies, 0.95), 2),
        "cold_start_ms": round(_percentile(arm["colds"], 0.50), 2),
        "process_starts": arm["process_starts"],
        "worker_restarts": max(0, arm["process_starts"] - 1),
        "output_bytes": output_bytes,
        "estimated_tokens": (output_bytes + 3) // 4,
        "transformed": changed,
        "expected_pass_through": total - changed,
        "fallback_rate": round((total - changed) / total, 4) if total else 0.0,
        "peak_rss_kb": arm["peak_rss_kb"],
        "wall_s": round(arm["wall_s"], 2),
    }
    summary.update(_aggregate_verdicts(records))
    return summary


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
        results[name] = _render_one(ws, python, name, text)
    return results


def _render_one(ws: Path, python: str, name: str, text: str) -> dict[str, Any]:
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
        refs = sorted(set(re.findall(r"blob:[0-9a-f]{64}", visible)))
        exact_recovery = visible == text
        if reply.get("recover_ref"):
            result = TerseService(ws).recover(reply["recover_ref"])
            exact_recovery = result.status == "ok" and result.data == text.encode()
        return {
            "action": reply["action"],
            "model_visible_bytes": len(visible.encode()),
            "estimated_tokens": estimate_tokens(len(visible.encode())),
            "exact_recovery": exact_recovery,
            "visible_meaning_ok": _meaning_ok(name, text.encode(), visible, refs),
            "recover_ref": reply.get("recover_ref"),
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


def _bridge_renderer_matrix(
    work: Path,
    ws: Path,
    python: str,
    data: dict[str, str],
    wrapper_log: Path,
    cache: dict[str, bytes | None],
) -> dict[str, Any]:
    """The real bridge for transport x renderer, with per-request verdicts."""
    results: dict[str, Any] = {}
    for name in ("nested_data", "precision_json"):
        text = data[name]
        arm: dict[str, Any] = {}
        for transport in ("oneshot", "worker"):
            for adaptive in (False, True):
                renderer = "adaptive" if adaptive else "legacy"
                run = _run_bridge(
                    work,
                    ws,
                    python,
                    transport,
                    [text] * 5,
                    warmup=1,
                    concurrency=1,
                    wrapper_log=wrapper_log,
                    adaptive=adaptive,
                    phase="renderer_matrix",
                    workload=name,
                    trial=0,
                )
                _verify_run(
                    ws,
                    run,
                    [text] * 5,
                    lambda record, name=name, renderer=renderer: _intended_action(name, renderer),
                    cache=cache,
                )
                arm[f"{transport}:{renderer}"] = _summarize(_merge([run]))
        results[name] = arm
    return results


def _mixed_oversized_burst(
    work: Path,
    ws: Path,
    python: str,
    data: dict[str, str],
    wrapper_log: Path,
    cache: dict[str, bytes | None],
) -> dict[str, Any]:
    """One 9 MiB request beside normal ones, in both orders, with a liveness probe."""
    big = "x" * (9 * 1024 * 1024)
    normal = data["verbose_test_failure"]
    results: dict[str, Any] = {}
    for transport in ("oneshot", "worker"):
        for order in ("big-first", "big-last"):
            burst = (
                [big, normal, normal, normal]
                if order == "big-first"
                else [
                    normal,
                    normal,
                    normal,
                    big,
                ]
            )
            big_index = burst.index(big)
            inputs = burst + [normal]
            run = _run_bridge(
                work,
                ws,
                python,
                transport,
                inputs,
                warmup=0,
                concurrency=4,
                wrapper_log=wrapper_log,
                phase="mixed",
                workload="mixed",
                trial=0,
                probe=True,
            )

            def intended(record: dict[str, Any], big_index: int = big_index) -> str:
                if record.get("probe"):
                    return "transform"
                return "pass" if record["ordinal"] == big_index else "transform"

            _verify_run(ws, run, inputs, intended, cache=cache)
            summary = _summarize(_merge([run]))
            summary["oversized_unchanged"] = not summary["unexpected_transforms"]
            results[f"{transport}:{order}"] = summary
    return results


def _context_tables(tmp: Path, python: str) -> dict[str, Any]:
    """Real context producer: repository map + symbol outlines through render_text."""
    from terse.application import TerseService
    from terse.core.context import render_text
    from terse.core.measurement import estimate_tokens

    ws = tmp / "ctx-ws"
    (ws / "pkg").mkdir(parents=True)
    for i in range(40):
        (ws / f"pkg/mod_{i:02d}.py").write_text(
            f"def shared_{i}():\n    return {i}\n" + "# shared pad\n" * 8
        )
    service = TerseService(ws)
    bundle = service.build_context(query="shared", max_candidates=64)
    legacy = render_text(bundle)
    adaptive = render_text(bundle, adaptive=True)
    # The omitted table reuses source refs, so bound the item section first.
    items_text = adaptive.split("omitted rows (ref,relpath,reason):", 1)[0]
    item_rows = [line for line in items_text.splitlines() if line.startswith("src_")]
    body_blocks = re.findall(
        r"^--- body (\d+) ---\n(.*?)(?=^--- body \d+ ---$|\Z)", items_text, re.M | re.S
    )
    expected = {item.relpath: item.body.rstrip("\n") for item in bundle.items}
    associated = len(item_rows) == len(body_blocks) == len(bundle.items)
    if associated:
        for position, (body_id, block) in enumerate(body_blocks):
            lines = expected.get(item_rows[position].split(",")[1], "").splitlines()
            if body_id != str(position + 1) or block.splitlines()[: len(lines)] != lines:
                associated = False
                break
    return {
        "items": len(bundle.items),
        "omitted": len(bundle.omitted),
        "legacy_bytes": len(legacy.encode()),
        "adaptive_bytes": len(adaptive.encode()),
        "legacy_tokens": estimate_tokens(len(legacy.encode())),
        "adaptive_tokens": estimate_tokens(len(adaptive.encode())),
        "items_table": "items (" in adaptive,
        "all_refs_visible": all(item.ref_id in adaptive for item in bundle.items),
        "all_bodies_visible": all(item.body.rstrip("\n") in adaptive for item in bundle.items),
        # Membership is not association: each body block must belong to the
        # row that names its path, in order.
        "bodies_associated": associated,
        # L4 items carry null line spans; span exactness is evidenced by the
        # recovery tests (tests/test_recover.py), not asserted here.
        "line_spans": "null-for-L4",
    }


QUALIFICATION_SCHEMA_VERSION = 2
REQUIRED_WORKLOADS = (
    "short_pass",
    "verbose_test_failure",
    "repetitive_rows",
    "source_snippet",
    "nested_data",
    "precision_json",
    "large_unicode",
    "near_limit",
)
REQUIRED_RENDERER_WORKLOADS = ("nested_data", "precision_json")
REQUIRED_HOOKS = ("execute.after", "tool.execute.after")
REQUIRED_RENDERER_ARMS = (
    "oneshot:legacy",
    "oneshot:adaptive",
    "worker:legacy",
    "worker:adaptive",
)
REQUIRED_MIXED_SCENARIOS = (
    "oneshot:big-first",
    "oneshot:big-last",
    "worker:big-first",
    "worker:big-last",
)
MIN_SUSTAINED_REQUESTS = 200
P95_LIMIT = 1.25
FALLBACK_ALLOWANCE = 0.05
MAX_SUSTAINED_STARTS = 2
MAX_RSS_GROWTH_KB = 30_000

# -- Benchmark policy: sequential, bounded, evidence-driven ------------------
#
# There is no universal sample count. A policy declares the decision, the
# error budget and the cost budget; a cell stops when its interval resolves
# it or when the budget is exhausted. The spending schedule
# alpha/(k*(k+1)) is a predeclared, sequentially valid allocation: the sum
# over all looks k=1..inf is alpha, so optional stopping does not inflate
# error. Any change to a declared dependency invalidates dependent cells.

EVIDENCE_SCHEMA_VERSION = 3
POLICY_SCHEMA_VERSION = 1
PERFORMANCE_METRICS = ("p50_delta", "p95_ratio", "fallback_delta")
METRIC_QUANTILE = {"p50_delta": 0.50, "p95_ratio": 0.95}
METRIC_LIMIT = {
    "p50_delta": 0.0,
    "p95_ratio": P95_LIMIT,
    "fallback_delta": FALLBACK_ALLOWANCE,
}
SEQUENTIAL_SPENDING = "alpha/(k*(k+1))"
DEPENDENCY_KEYS = (
    "source",
    "tests",
    "bridge",
    "fixtures",
    "runtime",
    "environment",
    "workloads",
    "oracle",
    "configuration",
    "policy",
)
COST_CAP_KEYS = (
    "max_blocks_per_cell",
    "max_requests",
    "max_process_starts",
    "max_wall_seconds",
)


def performance_cells() -> list[str]:
    """Every cell a full release decision must cover."""
    return [f"{name}/{metric}" for name in REQUIRED_WORKLOADS for metric in PERFORMANCE_METRICS]


def _split_cell(cell: str) -> tuple[str, str]:
    name, _, metric = cell.partition("/")
    return name, metric


def policy_template() -> dict[str, Any]:
    """Documented policy shape with every required choice left unset.

    Fields starting with ``_`` are documentation and are ignored by the
    validator. A template is not a policy: ``validate_policy`` rejects it
    until the decision owner fills in the risk and resource choices.
    """
    return {
        "_instructions": (
            "Fill every null. error_allocation must name each supported cell "
            "and sum to at most family_alpha. cost_caps are budgets, not "
            "statistical parameters."
        ),
        "schema_version": POLICY_SCHEMA_VERSION,
        "policy_id": None,
        "decision_owner": None,
        "baseline": None,
        "candidate": None,
        "supported_cells": None,
        "metrics": {
            metric: {
                "estimand": None,
                "limit": METRIC_LIMIT[metric],
                "strict": metric == "p50_delta",
            }
            for metric in PERFORMANCE_METRICS
        },
        "family_alpha": None,
        "error_allocation": None,
        "method": None,
        "assumptions": None,
        "looks": {"schedule": "every-block", "spending": SEQUENTIAL_SPENDING},
        "environment_controls": {},
        "cost_caps": {key: None for key in COST_CAP_KEYS},
        "invalidation_keys": None,
    }


def _nonempty(value: Any) -> bool:
    return isinstance(value, str) and bool(value.strip())


def _positive_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _finite_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def validate_policy(data: Any) -> tuple[dict[str, Any] | None, list[str]]:
    """Validate an independently supplied policy; never fill a missing choice."""
    if not isinstance(data, dict):
        return None, ["policy is not a JSON object"]
    policy = {key: value for key, value in data.items() if not key.startswith("_")}
    template = {key: value for key, value in policy_template().items() if not key.startswith("_")}
    problems: list[str] = []
    for key in template:
        if key not in policy:
            problems.append(f"policy missing {key}")
    for key in sorted(set(policy) - set(template)):
        problems.append(f"policy has unexpected {key}")

    if policy.get("schema_version") != POLICY_SCHEMA_VERSION:
        problems.append(f"policy schema_version must be {POLICY_SCHEMA_VERSION}")
    for key in ("policy_id", "decision_owner"):
        if not _nonempty(policy.get(key)):
            problems.append(f"policy {key} must be a non-empty string")
    baseline = policy.get("baseline")
    candidate = policy.get("candidate")
    if baseline not in ("oneshot", "worker"):
        problems.append("policy baseline must be oneshot or worker")
    if candidate not in ("oneshot", "worker"):
        problems.append("policy candidate must be oneshot or worker")
    if baseline == candidate:
        problems.append("policy baseline and candidate must differ")

    cells = policy.get("supported_cells")
    if not isinstance(cells, list) or not cells or not all(_nonempty(cell) for cell in cells):
        problems.append("policy supported_cells must be a non-empty list of cell ids")
        cells = []
    elif len(set(cells)) != len(cells):
        problems.append("policy supported_cells contains duplicates")
    known = set(performance_cells())
    for cell in cells:
        if cell not in known:
            problems.append(f"policy supported_cells has unknown cell {cell}")

    metrics = policy.get("metrics")
    used_metrics = {_split_cell(cell)[1] for cell in cells if cell in known}
    if not isinstance(metrics, dict):
        problems.append("policy metrics must be an object")
    else:
        for metric in sorted(set(metrics) - set(PERFORMANCE_METRICS)):
            problems.append(f"policy metrics has unknown metric {metric}")
        for metric in PERFORMANCE_METRICS:
            entry = metrics.get(metric)
            if metric not in used_metrics:
                continue
            if not isinstance(entry, dict):
                problems.append(f"policy metrics {metric} must be an object")
                continue
            if not _nonempty(entry.get("estimand")):
                problems.append(f"policy metrics {metric} estimand must be declared")
            if entry.get("limit") != METRIC_LIMIT[metric]:
                problems.append(
                    f"policy metrics {metric} limit must keep the inherited product "
                    f"limit {METRIC_LIMIT[metric]}"
                )
            if entry.get("strict") is not (metric == "p50_delta"):
                problems.append(f"policy metrics {metric} strict flag is wrong")

    family = policy.get("family_alpha")
    if not _finite_number(family) or not 0 < float(family) < 1:
        problems.append("policy family_alpha must be a number in (0, 1)")
        family = None
    allocation = policy.get("error_allocation")
    if not isinstance(allocation, dict):
        problems.append("policy error_allocation must be an object")
    else:
        if set(allocation) != set(cells):
            problems.append("policy error_allocation must name exactly the supported cells")
        total = 0.0
        for cell, share in allocation.items():
            if not _finite_number(share) or float(share) <= 0:
                problems.append(f"policy error_allocation {cell} must be a positive number")
            else:
                total += float(share)
        if family is not None and total > float(family) + 1e-12:
            problems.append(
                f"policy error_allocation sums to {total!r}, above family_alpha {family!r}"
            )

    if policy.get("method") != "dkw-cdf-sequential":
        problems.append("policy method must be dkw-cdf-sequential")
    assumptions = policy.get("assumptions")
    if (
        not isinstance(assumptions, list)
        or not assumptions
        or not all(_nonempty(item) for item in assumptions)
    ):
        problems.append("policy assumptions must be a non-empty list of strings")
    if policy.get("looks") != {"schedule": "every-block", "spending": SEQUENTIAL_SPENDING}:
        problems.append("policy looks must predeclare every-block looks and the fixed spending")

    controls = policy.get("environment_controls")
    if not isinstance(controls, dict) or not all(
        isinstance(key, str) and isinstance(value, str) for key, value in controls.items()
    ):
        problems.append("policy environment_controls must map names to strings")

    caps = policy.get("cost_caps")
    if not isinstance(caps, dict):
        problems.append("policy cost_caps must be an object")
    else:
        for key in COST_CAP_KEYS:
            if not _positive_int(caps.get(key)):
                problems.append(f"policy cost_caps {key} must be a positive integer")
        for key in sorted(set(caps) - set(COST_CAP_KEYS)):
            problems.append(f"policy cost_caps has unexpected {key}")

    keys = policy.get("invalidation_keys")
    if (
        not isinstance(keys, list)
        or not keys
        or len(set(keys)) != len(keys)
        or not all(key in DEPENDENCY_KEYS for key in keys)
    ):
        problems.append("policy invalidation_keys must be unique declared dependency names")

    if problems:
        return None, problems
    return policy, []


def policy_digest(policy: dict[str, Any]) -> str:
    """Canonical identity of one validated policy."""
    canonical = json.dumps(policy, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode()).hexdigest()


def _finite(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(float(value))
    )


def _count(value: Any) -> bool:
    """Counts are nonnegative integers; booleans and fractions are not counts."""
    return isinstance(value, int) and not isinstance(value, bool) and value >= 0


@functools.cache
def _revision_exists(revision: str) -> bool:
    """A revision identity is real only when the local object store has it."""
    result = subprocess.run(
        ["git", "cat-file", "-e", f"{revision}^{{commit}}"],
        cwd=REPO,
        capture_output=True,
    )
    return result.returncode == 0


def _versions_problems(versions: Any, context: dict[str, Any] | None) -> list[str]:
    problems: list[str] = []
    if not isinstance(versions, dict):
        return ["missing versions section"]
    required = set(VERSION_FIELDS)
    missing = sorted(required - set(versions))
    if missing:
        problems.append(f"versions missing {', '.join(missing)}")
    unexpected = sorted(set(versions) - required)
    if unexpected:
        problems.append(f"versions has unexpected {', '.join(unexpected)}")
    if context is None:
        problems.append("trusted run context unavailable: a fresh report cannot qualify")
        return problems
    for key in VERSION_FIELDS:
        value = versions.get(key)
        expected = context.get(key)
        if type(value) is not type(expected) or value != expected:
            problems.append(
                f"versions {key} {value!r} does not match the trusted context {expected!r}"
            )
    revision = versions.get("terse_head")
    if isinstance(revision, str) and revision and not _revision_exists(revision):
        problems.append(f"terse_head {revision[:12]}… does not resolve in this repository")
    return problems


def _summary_problems(scope: str, label: str, summary: Any) -> tuple[list[str], list[str]]:
    """Return (integrity, malformed) problems for one measured arm summary."""
    integrity: list[str] = []
    malformed: list[str] = []
    if not isinstance(summary, dict):
        return integrity, [f"{scope}/{label}: missing arm summary"]
    counts = (
        "requests",
        "unique_keys",
        "transforms_expected",
        "transforms_verified",
        "recovery_checked",
        "recovery_verified",
        "transformed",
        "probes",
        "probes_ok",
    )
    for field in counts:
        value = summary.get(field)
        if _count(value):
            continue
        if isinstance(value, int) and not isinstance(value, bool) and value < 0:
            malformed.append(f"{scope}/{label}: negative {field}")
        else:
            malformed.append(f"{scope}/{label}: missing or malformed {field}")
    for field in ("p50_ms", "p95_ms"):
        value = summary.get(field)
        if not _finite(value) or value < 0:
            malformed.append(f"{scope}/{label}: missing or malformed {field}")
    fallback = summary.get("fallback_rate")
    if not _finite(fallback) or not 0 <= fallback <= 1:
        malformed.append(f"{scope}/{label}: fallback_rate outside [0, 1]")
    for field in ("visible_meaning_failed", "visible_meaning_unproven"):
        value = summary.get(field)
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            malformed.append(f"{scope}/{label}: missing or malformed {field}")
    outcomes = summary.get("outcomes")
    if not isinstance(outcomes, dict) or not outcomes:
        malformed.append(f"{scope}/{label}: missing outcomes")
    elif any(not isinstance(name, str) or not _count(value) for name, value in outcomes.items()):
        malformed.append(f"{scope}/{label}: malformed outcomes")
    if malformed:
        return integrity, malformed
    if summary["p50_ms"] > summary["p95_ms"]:
        malformed.append(f"{scope}/{label}: p50_ms above p95_ms (inconsistent percentiles)")
    if summary["transforms_verified"] > summary["transforms_expected"]:
        integrity.append(f"{scope}/{label}: more transforms verified than expected")
    if summary["recovery_verified"] > summary["recovery_checked"]:
        integrity.append(f"{scope}/{label}: more recoveries verified than checked")
    if summary["probes_ok"] > summary["probes"]:
        integrity.append(f"{scope}/{label}: more probes succeeded than ran")
    if summary["transforms_verified"] != summary["transforms_expected"]:
        integrity.append(f"{scope}/{label}: expected transform did not succeed")
    # One recovery verdict per required transformation: a single check can
    # never cover a whole batch, and verified must equal checked.
    if summary["recovery_checked"] != summary["transforms_expected"]:
        integrity.append(
            f"{scope}/{label}: recovery checked {summary['recovery_checked']} of "
            f"{summary['transforms_expected']} expected transforms"
        )
    if summary["recovery_verified"] != summary["recovery_checked"]:
        integrity.append(f"{scope}/{label}: unverified transform")
    if summary["transformed"] > summary["requests"]:
        integrity.append(f"{scope}/{label}: more transforms than requests")
    if summary["transforms_expected"] > summary["requests"]:
        integrity.append(f"{scope}/{label}: more expected transforms than requests")
    if summary["requests"] <= 0:
        malformed.append(f"{scope}/{label}: no measured requests")
    if summary.get("unique_keys") != summary["requests"]:
        integrity.append(f"{scope}/{label}: duplicate or absent request IDs")
    if summary.get("missing_originals"):
        integrity.append(f"{scope}/{label}: request without an input manifest entry")
    if summary.get("recovery_failed"):
        integrity.append(f"{scope}/{label}: recovery mismatch")
    if summary.get("visible_meaning_failed"):
        integrity.append(f"{scope}/{label}: changed visible meaning")
    if summary.get("visible_meaning_unproven"):
        malformed.append(f"{scope}/{label}: visible meaning unproven")
    if summary.get("unexpected_transforms"):
        integrity.append(f"{scope}/{label}: unexpected transform on a pass-intended request")
    if summary.get("unexpected_fallbacks"):
        integrity.append(f"{scope}/{label}: expected transform did not succeed")
    if summary.get("transformed", 0) > 0 and summary.get("recovery_checked", 0) == 0:
        integrity.append(f"{scope}/{label}: unverified transform")
    if isinstance(outcomes, dict):
        if sum(outcomes.values()) != summary["requests"]:
            integrity.append(f"{scope}/{label}: outcomes do not reconcile with requests")
        if summary["transforms_expected"] > 0 and outcomes.get("success", 0) <= 0:
            integrity.append(f"{scope}/{label}: no successful request despite expected transforms")
        if outcomes.get("error"):
            integrity.append(f"{scope}/{label}: {outcomes['error']} failed request(s)")
    return integrity, malformed


def _expected_requests(name: str, pairs: int) -> int:
    per_run = {"near_limit": 3, "large_unicode": 10}.get(name, 20)
    return (per_run - 1) * pairs  # one warm-up request per run is excluded


def _expected_burst(name: str) -> int:
    burst = 8 if name == "near_limit" else 40
    return burst - (8 if burst >= 40 else 1)


# -- Sequential inference ----------------------------------------------------


def _spend_fraction(look: int) -> float:
    """Share of a cell's alpha spent at look k; the sum over all looks is 1."""
    if look < 1:
        raise ValueError("looks start at 1")
    return 1.0 / (look * (look + 1))


def _dkw_from_sorted(
    ordered: list[float], quantile: float, delta: float
) -> tuple[float, float | None]:
    """DKW band from an already sorted sample (incremental in the look loop)."""
    count = len(ordered)
    if count == 0:
        return 0.0, None
    epsilon = math.sqrt(math.log(2.0 / delta) / (2.0 * count))

    def invert(target: float) -> float | None:
        if target <= 0.0:
            return 0.0
        if target > 1.0:
            return None
        rank = max(1, min(count, math.ceil(target * count)))
        return ordered[rank - 1]

    lower = invert(quantile - epsilon)
    return (0.0 if lower is None else lower), invert(quantile + epsilon)


def _dkw_quantile(
    samples: list[float], quantile: float, delta: float
) -> tuple[float, float | None]:
    """Distribution-free CDF band inverted at one quantile.

    epsilon = sqrt(log(2/delta)/(2n)) by DKW. Latency has nonnegative
    support, so the lower end is 0 when the rank is unavailable. The upper
    end is open (None) when q+epsilon > 1: an unknown tail is never clipped
    to the observed maximum.
    """
    return _dkw_from_sorted(sorted(samples), quantile, delta)


def _hoeffding_radius(delta: float, count: int) -> float:
    """Two-sided Hoeffding radius for bounded independent observations."""
    return math.sqrt(2.0 * math.log(2.0 / delta) / count)


@dataclass(frozen=True)
class _Block:
    index: int
    order: tuple[str, ...]
    samples: dict[str, tuple[float, ...]]
    requests: dict[str, int]
    unchanged: dict[str, int]
    failures: dict[str, int]
    warmups: dict[str, int]
    process_starts: dict[str, int]
    wall_s: dict[str, float]
    representative: int


def _representative(index: int, count: int) -> int:
    """Predeclared representative draw: seeded by the block id, not the data.

    One draw per independent block preserves the request-level estimand
    without treating correlated calls inside a warm process as replicates.
    """
    return random.Random(SEED + index).randrange(count)


def _blocks_problems(raw: Any) -> list[str]:
    """Structural problems in raw matched blocks; every failure is retained."""
    if not isinstance(raw, list) or not raw:
        return ["blocks must be a non-empty list"]
    problems: list[str] = []
    orders: Counter[tuple[str, ...]] = Counter()
    for index, block in enumerate(raw):
        if not isinstance(block, dict):
            problems.append(f"block {index} is not an object")
            continue
        if block.get("block") != index:
            problems.append(f"block {index} has id {block.get('block')!r}")
        order = block.get("order")
        if not isinstance(order, list) or len(order) != 2 or set(order) != {"oneshot", "worker"}:
            problems.append(f"block {index} order is not a permutation of both arms")
        else:
            orders[tuple(order)] += 1
        arms = block.get("arms")
        if not isinstance(arms, dict) or set(arms) != {"oneshot", "worker"}:
            problems.append(f"block {index} must carry both arms exactly once")
            continue
        lengths: dict[str, int] = {}
        for arm_name in ("oneshot", "worker"):
            arm = arms.get(arm_name)
            if not isinstance(arm, dict):
                problems.append(f"block {index}/{arm_name} is not an object")
                continue
            samples = arm.get("samples")
            if (
                not isinstance(samples, list)
                or not samples
                or not all(_finite_number(value) and value >= 0 for value in samples)
            ):
                problems.append(f"block {index}/{arm_name} has malformed samples")
                continue
            lengths[arm_name] = len(samples)
            for field in ("requests", "warmup_requests", "unchanged", "failures", "process_starts"):
                if not _count(arm.get(field)):
                    problems.append(f"block {index}/{arm_name} has malformed {field}")
            if not _finite_number(arm.get("wall_s")) or arm["wall_s"] < 0:
                problems.append(f"block {index}/{arm_name} has malformed wall_s")
            if arm.get("requests") != len(samples):
                problems.append(f"block {index}/{arm_name} requests do not match samples")
            if arm.get("unchanged", 0) > arm.get("requests", 0):
                problems.append(f"block {index}/{arm_name} unchanged exceeds requests")
            if arm.get("failures", 0) > arm.get("requests", 0):
                problems.append(f"block {index}/{arm_name} failures exceed requests")
        if len(set(lengths.values())) > 1:
            problems.append(f"block {index} arms have unequal exposure")
        representative = block.get("representative_ordinal")
        if lengths:
            size = min(lengths.values())
            if not _count(representative) or representative >= size:
                problems.append(f"block {index} has malformed representative ordinal")
            elif representative != _representative(index, size):
                problems.append(f"block {index} representative ordinal is not the predeclared draw")
    if (
        orders
        and abs(orders.get(("oneshot", "worker"), 0) - orders.get(("worker", "oneshot"), 0)) > 1
    ):
        problems.append("arm order is not balanced across blocks")
    return problems


def _parse_blocks(raw: list[dict[str, Any]]) -> list[_Block]:
    blocks: list[_Block] = []
    for index, block in enumerate(raw):
        arms = block["arms"]
        blocks.append(
            _Block(
                index=index,
                order=tuple(block["order"]),
                samples={name: tuple(arm["samples"]) for name, arm in arms.items()},
                requests={name: arm["requests"] for name, arm in arms.items()},
                unchanged={name: arm["unchanged"] for name, arm in arms.items()},
                failures={name: arm["failures"] for name, arm in arms.items()},
                warmups={name: arm["warmup_requests"] for name, arm in arms.items()},
                process_starts={name: arm["process_starts"] for name, arm in arms.items()},
                wall_s={name: arm["wall_s"] for name, arm in arms.items()},
                representative=block["representative_ordinal"],
            )
        )
    return blocks


def _verdict(metric: str, lower: float | None, upper: float | None) -> dict[str, Any]:
    limit = METRIC_LIMIT[metric]
    if lower is None or upper is None:
        return {"status": "UNPROVEN", "reason": "open or invalid bound"}
    if metric == "p50_delta":
        if upper < limit:
            return {"status": "PASS", "reason": "whole interval shows a strict improvement"}
        if lower >= limit:
            return {"status": "FAIL", "reason": "whole interval violates the strict improvement"}
    else:
        if upper <= limit:
            return {"status": "PASS", "reason": f"whole interval at or below {limit}"}
        if lower > limit:
            return {"status": "FAIL", "reason": f"whole interval above {limit}"}
    return {
        "status": "UNPROVEN",
        "reason": (f"interval [{lower:.6g}, {upper:.6g}] contains the limit {limit}"),
    }


def _cell_status(
    metric: str,
    blocks: list[_Block],
    alpha_share: float,
    baseline: str,
    candidate: str,
) -> dict[str, Any]:
    """Evaluate one cell after every block until it resolves or runs out.

    Sorted samples are maintained incrementally so a long look sequence stays
    cheap; every look still uses exactly the DKW/Hoeffding formula.
    """
    failed = [
        block.index for block in blocks if block.failures[baseline] or block.failures[candidate]
    ]
    if failed:
        return {
            "status": "FAIL",
            "reason": f"failed request retained in block {failed[0]}",
            "looks": [],
            "spent_alpha": 0.0,
        }
    looks: list[dict[str, Any]] = []
    spent = 0.0
    status, reason = "UNPROVEN", "no look yet"
    base_sorted: list[float] = []
    cand_sorted: list[float] = []
    differences: list[float] = []
    running = 0.0
    for look, block in enumerate(blocks, start=1):
        delta = alpha_share * _spend_fraction(look)
        spent += delta
        if metric in METRIC_QUANTILE:
            arm_delta = delta / 2.0
            bisect.insort(base_sorted, block.samples[baseline][block.representative])
            bisect.insort(cand_sorted, block.samples[candidate][block.representative])
            quantile = METRIC_QUANTILE[metric]
            base_low, base_high = _dkw_from_sorted(base_sorted, quantile, arm_delta)
            cand_low, cand_high = _dkw_from_sorted(cand_sorted, quantile, arm_delta)
            if base_high is None or cand_high is None:
                lower = upper = None
            elif metric == "p50_delta":
                lower = cand_low - base_high
                upper = cand_high - base_low
            elif base_low <= 0 or cand_low <= 0:
                lower = upper = None
            else:
                lower = cand_low / base_high
                upper = cand_high / base_low
        else:
            difference = (block.unchanged[candidate] / block.requests[candidate]) - (
                block.unchanged[baseline] / block.requests[baseline]
            )
            differences.append(difference)
            running += difference
            mean = running / len(differences)
            radius = _hoeffding_radius(delta, len(differences))
            lower = max(-1.0, mean - radius)
            upper = min(1.0, mean + radius)
        verdict = _verdict(metric, lower, upper)
        looks.append(
            {
                "look": look,
                "n": look,
                "delta": delta,
                "spent": spent,
                "lower": lower,
                "upper": upper,
                "status": verdict["status"],
                "reason": verdict["reason"],
            }
        )
        status, reason = verdict["status"], verdict["reason"]
        if status in ("PASS", "FAIL"):
            break
    return {"status": status, "reason": reason, "looks": looks, "spent_alpha": spent}


def _minimum_blocks_for_finite_p95(alpha_share: float) -> int | None:
    """Smallest look count whose DKW upper p95 bound is finite.

    The upper bound exists only while epsilon < 1 - q. Spending shrinks with
    the look count, so solve the fixed point rather than assuming look 1.
    """
    count = 1
    while count < 10_000_000:
        arm_delta = (alpha_share * _spend_fraction(count)) / 2.0
        epsilon = math.sqrt(math.log(2.0 / arm_delta) / (2.0 * count))
        if epsilon < 1.0 - METRIC_QUANTILE["p95_ratio"]:
            return count
        needed = math.ceil(
            math.log(2.0 / arm_delta) / (2.0 * (1.0 - METRIC_QUANTILE["p95_ratio"]) ** 2)
        )
        count = max(count + 1, needed)
    return None


def qualification(
    report: dict[str, Any],
    *,
    quick: bool = False,
    expected_digest: str | None = None,
    policy: dict[str, Any] | None = None,
    **kwargs: Any,
) -> dict[str, Any]:
    """Fresh qualification against the trusted context of this checkout.

    Expected values come from the environment, never from the report under
    test. A report from another revision, tree, runtime, platform or oracle is
    rejected. `expected_digest` is only a redundant caller check: it can add a
    reason but can never bypass the trusted context. The policy for sequential
    evidence is supplied independently of the report. Exact historical replay
    goes through `replay_qualification` or a registered immutable fixture.
    """
    expected_reuse_sha256 = kwargs.pop("expected_reuse_sha256", None)
    actual_reuse_sha256 = kwargs.pop("actual_reuse_sha256", None)
    if kwargs:
        unexpected = ", ".join(sorted(kwargs))
        raise TypeError(f"qualification() got unexpected keyword arguments: {unexpected}")
    if (
        report.get("kind") == "worker-paired-evidence"
        and report.get("schema_version") == EVIDENCE_SCHEMA_VERSION
    ):
        return _qualify_v3(
            report,
            policy=policy,
            context=_trusted_versions(),
            quick=quick,
            expected_reuse_sha256=expected_reuse_sha256,
            actual_reuse_sha256=actual_reuse_sha256,
        )
    # Exact replay of a registered immutable fixture trusts no report field:
    # the whole-report identity already proved it.
    context = None if _historical_fixture(report) is not None else _trusted_versions()
    return _qualify(report, quick=quick, context=context, expected_digest=expected_digest)


# Canonical sha256 of immutable, registered historical reports. Identity is the
# whole serialized report, never a field the report itself could relabel.
HISTORICAL_FIXTURES = {
    "6c5c59bbe57f2529c73c489cf41613e7aeba17f161653169858f83628ed62cda": (
        "m25-m32/worker_paired-30pairs"
    ),
}


def _canonical_report_hash(report: dict[str, Any]) -> str | None:
    try:
        return hashlib.sha256(_serialize_report(report).encode()).hexdigest()
    except (TypeError, ValueError):
        return None


def _historical_fixture(report: dict[str, Any]) -> str | None:
    digest = _canonical_report_hash(report)
    return HISTORICAL_FIXTURES.get(digest) if digest is not None else None


def replay_qualification(
    report: dict[str, Any], context: dict[str, Any], *, quick: bool = False
) -> dict[str, Any]:
    """Qualify a historical report only within its frozen manifest scope.

    The manifest must carry the full bound context plus a `fixture_id`; it is
    supplied by the caller from an immutable source and is never derived from
    the submitted report. The result is labelled as historical replay and is
    not a current qualification.
    """
    if not isinstance(context, dict) or _empty_string(context.get("fixture_id")):
        return {
            "schema_version": QUALIFICATION_SCHEMA_VERSION,
            "scope": "historical replay refused: no trusted immutable fixture identity",
            "configurations": {},
            "reasons": ["historical replay requires a fixture_id from an immutable manifest"],
            "defaults_changed": False,
        }
    result = _qualify(report, quick=quick, context=context)
    result["scope"] = (
        f"historical replay of fixture {context['fixture_id']}: "
        "not a qualification of the current checkout"
    )
    return result


def _empty_string(value: Any) -> bool:
    return not isinstance(value, str) or not value.strip()


def _qualify(
    report: dict[str, Any],
    *,
    quick: bool,
    context: dict[str, Any] | None,
    expected_digest: str | None = None,
    performance: dict[str, Any] | None = None,
    require_workloads: bool = True,
    extra_insufficient: list[str] | None = None,
) -> dict[str, Any]:
    """Evidence-driven qualification with a separate status per configuration.

    Old reports without request-level proof are incomplete, not promotable.
    ``performance`` replaces the fixed-count point checks with sequential
    decisions; ``require_workloads`` is false for a partial sequential trace
    whose uncovered workloads are reported as UNPROVEN instead.
    """
    insufficient: list[str] = list(extra_insufficient or [])
    scoped: dict[str, list[str]] = {}
    transport: list[str] = []
    renderer: list[str] = []
    historical = _historical_fixture(report) if context is None else None

    def scope_reasons(scope: str) -> list[str]:
        return scoped.setdefault(scope, [])

    if report.get("schema_version") != QUALIFICATION_SCHEMA_VERSION:
        insufficient.append(
            f"report schema version {report.get('schema_version')!r}: request-level evidence "
            "required; old reports cannot be promoted retroactively"
        )
    if report.get("kind") != "worker-paired-benchmark":
        insufficient.append(f"unexpected report kind {report.get('kind')!r}")
    if report.get("evidence_kind") != "measured":
        insufficient.append("synthetic-only evidence cannot qualify a default")
    versions = report.get("versions")
    if historical is not None:
        # Exact replay of an immutable fixture: the whole-report hash is the
        # proof, so no field is trusted from the report itself.
        pass
    else:
        insufficient.extend(_versions_problems(versions, context))
    if expected_digest is not None:
        digest = versions.get("diff_digest") if isinstance(versions, dict) else None
        if digest != expected_digest:
            insufficient.append(
                f"candidate digest {str(digest)[:12]}… does not match the caller's expected digest"
            )
    input_bytes = report.get("input_bytes")
    if not isinstance(input_bytes, dict) or set(input_bytes) != set(REQUIRED_WORKLOADS):
        insufficient.append("input_bytes does not identify every required workload")
    elif any(not _count(value) or value <= 0 for value in input_bytes.values()):
        insufficient.append("input_bytes contains a malformed identity")
    if quick:
        insufficient.append("quick run cannot qualify a default")
    pairs = report.get("pairs")
    if performance is None:
        if not isinstance(pairs, int) or isinstance(pairs, bool) or pairs < 1:
            insufficient.append(f"missing matched pairs: {pairs!r}")
        if report.get("diagnostic_only") is True and historical is None:
            insufficient.append("fixed-count diagnostic run has no promotion authority")

    workloads = report.get("workloads")
    if not isinstance(workloads, dict):
        insufficient.append("missing workloads section")
        workloads = {}
    for name in REQUIRED_WORKLOADS:
        entry = workloads.get(name)
        if not isinstance(entry, dict):
            if require_workloads:
                insufficient.append(f"missing required workload {name}")
            continue
        for phase in ("sequential", "burst"):
            for arm in ("oneshot", "worker"):
                summary = (entry.get(phase) or {}).get(arm)
                integrity, malformed = _summary_problems(
                    f"{arm}:legacy", f"{name}/{phase}", summary
                )
                scope_reasons(f"{arm}:legacy").extend(integrity)
                insufficient.extend(malformed)
        sequential = entry.get("sequential") or {}
        if performance is None:
            for arm in ("oneshot", "worker"):
                summary = sequential.get(arm)
                if isinstance(summary, dict) and isinstance(pairs, int):
                    expected = _expected_requests(name, pairs)
                    if summary.get("requests") != expected:
                        insufficient.append(
                            f"{name}/{arm}: {summary.get('requests')!r} requests, "
                            f"expected {expected}"
                        )
        burst = entry.get("burst") or {}
        for arm in ("oneshot", "worker"):
            summary = burst.get(arm)
            if isinstance(summary, dict) and summary.get("requests") != _expected_burst(name):
                insufficient.append(
                    f"{name}/burst/{arm}: {summary.get('requests')!r} requests, "
                    f"expected {_expected_burst(name)}"
                )

    performance_failures: list[str] = []
    if performance is None:
        improved = 0
        for name in REQUIRED_WORKLOADS:
            entry = workloads.get(name) or {}
            sequential = entry.get("sequential") or {}
            oneshot = sequential.get("oneshot") or {}
            worker = sequential.get("worker") or {}
            if not (
                _finite(oneshot.get("p50_ms"))
                and _finite(worker.get("p50_ms"))
                and _finite(oneshot.get("p95_ms"))
                and _finite(worker.get("p95_ms"))
            ):
                continue
            if worker["p50_ms"] < oneshot["p50_ms"]:
                improved += 1
            if worker["p95_ms"] > oneshot["p95_ms"] * P95_LIMIT:
                transport.append(f"{name}: worker warm p95 above {P95_LIMIT}x one-shot")
            if worker["fallback_rate"] > oneshot["fallback_rate"] + FALLBACK_ALLOWANCE:
                transport.append(
                    f"{name}: worker fallback rate increase above {FALLBACK_ALLOWANCE}"
                )
        if improved == 0:
            transport.append("no warm p50 latency improvement")
    else:
        performance_problems = set(performance.get("problems") or ())
        for cell, decision in sorted(performance.get("cells", {}).items()):
            if decision.get("status") == "FAIL":
                performance_failures.append(
                    f"performance {cell}: {decision.get('reason', 'failed')}"
                )
            elif (
                decision.get("status") == "UNPROVEN"
                and decision.get("reused") is True
                and f"{cell}: {decision.get('reason')}" in performance_problems
            ):
                insufficient.append(f"{cell}: {decision.get('reason')}")
        # UNPROVEN cells are reported in the typed performance section: they
        # block promotion but do not erase a separately qualified configuration.

    sustained = report.get("sustained_run")
    if not isinstance(sustained, dict):
        insufficient.append("missing sustained run")
    else:
        if sustained.get("requests", 0) < MIN_SUSTAINED_REQUESTS:
            insufficient.append(
                f"sustained run has {sustained.get('requests')!r} requests, "
                f"expected at least {MIN_SUSTAINED_REQUESTS}"
            )
        if not _finite(sustained.get("process_starts")) or not _finite(
            sustained.get("rss_growth_kb")
        ):
            insufficient.append("sustained run metrics are malformed")
        else:
            if sustained["process_starts"] > MAX_SUSTAINED_STARTS:
                transport.append(
                    f"{sustained['process_starts']} worker process starts during a sustained run"
                )
            if sustained["rss_growth_kb"] > MAX_RSS_GROWTH_KB:
                transport.append(
                    f"RSS grew {sustained['rss_growth_kb']} KiB during a sustained run"
                )
        integrity, malformed = _summary_problems("worker:legacy", "sustained", sustained)
        scope_reasons("worker:legacy").extend(integrity)
        insufficient.extend(malformed)

    hook_runs = report.get("hook_runs")
    if not isinstance(hook_runs, dict):
        insufficient.append("missing hook_runs section")
        hook_runs = {}
    for hook_name in REQUIRED_HOOKS:
        summary = hook_runs.get(hook_name)
        if not isinstance(summary, dict):
            insufficient.append(f"missing hook run {hook_name}")
            continue
        integrity, malformed = _summary_problems(f"hook:{hook_name}", hook_name, summary)
        scope_reasons("oneshot:adaptive").extend(integrity)
        insufficient.extend(malformed)

    renderer_paired = report.get("renderer_paired")
    if not isinstance(renderer_paired, dict):
        insufficient.append("missing renderer_paired section")
        renderer_paired = {}
    for name in REQUIRED_RENDERER_WORKLOADS:
        entry = renderer_paired.get(name)
        if not isinstance(entry, dict):
            insufficient.append(f"missing renderer_paired workload {name}")
            continue
        for arm in ("legacy", "adaptive"):
            data = entry.get(arm)
            if not isinstance(data, dict):
                insufficient.append(f"renderer_paired {name}/{arm}: missing arm")
                continue
            if data.get("exact_recovery") is not True:
                renderer.append(f"renderer {name}/{arm}: exact recovery failed")
            if data.get("visible_meaning_ok") is not True:
                renderer.append(f"renderer {name}/{arm}: visible meaning changed")
            if not _finite(data.get("model_visible_bytes")):
                insufficient.append(f"renderer_paired {name}/{arm}: malformed visible bytes")
        legacy = entry.get("legacy") or {}
        adaptive = entry.get("adaptive") or {}
        if (
            _finite(legacy.get("model_visible_bytes"))
            and _finite(adaptive.get("model_visible_bytes"))
            and adaptive["model_visible_bytes"] > legacy["model_visible_bytes"]
        ):
            renderer.append(
                f"renderer {name}: adaptive grew model-visible bytes "
                f"({legacy['model_visible_bytes']} -> {adaptive['model_visible_bytes']})"
            )
        if entry.get("regression") is not False:
            renderer.append(f"renderer {name}: regression flag is not false")

    matrix = report.get("renderer_matrix")
    if not isinstance(matrix, dict):
        insufficient.append("missing renderer_matrix section")
        matrix = {}
    for name in REQUIRED_RENDERER_WORKLOADS:
        arms = matrix.get(name)
        if not isinstance(arms, dict):
            insufficient.append(f"missing renderer_matrix workload {name}")
            continue
        for arm_name in arms:
            if arm_name not in REQUIRED_RENDERER_ARMS:
                renderer.append(f"renderer {name}: unexpected renderer arm {arm_name}")
        for arm_name in REQUIRED_RENDERER_ARMS:
            summary = arms.get(arm_name)
            transport_name, _, renderer_name = arm_name.partition(":")
            integrity, malformed = _summary_problems(
                f"{transport_name}:{renderer_name}", f"renderer_matrix/{name}", summary
            )
            scope_reasons(f"{transport_name}:{renderer_name}").extend(integrity)
            insufficient.extend(malformed)
            if (
                renderer_name == "adaptive"
                and isinstance(summary, dict)
                and summary.get("transformed", 0) == 0
            ):
                renderer.append(f"renderer {name}/{arm_name}: adaptive lost every eligible result")

    mixed = report.get("mixed_burst")
    if not isinstance(mixed, dict):
        insufficient.append("missing mixed_burst section")
        mixed = {}
    for scenario in REQUIRED_MIXED_SCENARIOS:
        summary = mixed.get(scenario)
        transport_name = scenario.split(":", 1)[0]
        integrity, malformed = _summary_problems(
            f"{transport_name}:legacy", f"mixed/{scenario}", summary
        )
        if isinstance(summary, dict):
            if summary.get("probes") != 1:
                integrity.append(f"mixed/{scenario}: planned probe missing")
            if summary.get("probes_ok") != summary.get("probes"):
                integrity.append(f"mixed/{scenario}: probe after the burst did not succeed")
            if summary.get("oversized_unchanged") is not True:
                integrity.append(f"mixed/{scenario}: oversized payload was not left unchanged")
            if transport_name == "worker" and summary.get("worker_restarts", 1) != 0:
                integrity.append(f"mixed/{scenario}: worker restarted during the burst")
        scope_reasons(f"{transport_name}:legacy").extend(integrity)
        insufficient.extend(malformed)

    tables = report.get("context_tables")
    if not isinstance(tables, dict):
        insufficient.append("missing context_tables section")
    else:
        if tables.get("all_refs_visible") is not True:
            renderer.append("context tables: references missing")
        if tables.get("all_bodies_visible") is not True:
            renderer.append("context tables: bodies missing")
        if tables.get("bodies_associated") is not True:
            renderer.append("context tables: body association mismatch")
        if _finite(tables.get("adaptive_bytes")) and _finite(tables.get("legacy_bytes")):
            if tables["adaptive_bytes"] > tables["legacy_bytes"]:
                renderer.append("context tables: adaptive grew model-visible bytes")
        else:
            insufficient.append("context tables: malformed byte counts")

    worker_legacy = (
        insufficient
        + performance_failures
        + scope_reasons("oneshot:legacy")
        + scope_reasons("worker:legacy")
        + transport
    )
    adaptive_oneshot = (
        insufficient
        + performance_failures
        + scope_reasons("oneshot:adaptive")
        + scope_reasons("oneshot:legacy")
        + renderer
    )
    adaptive_worker = (
        insufficient
        + performance_failures
        + scope_reasons("worker:adaptive")
        + scope_reasons("worker:legacy")
        + renderer
        + transport
    )
    combined = (
        insufficient
        + performance_failures
        + [reason for scope in sorted(scoped) for reason in scoped[scope]]
        + transport
        + renderer
    )

    def status(reasons: list[str]) -> dict[str, Any]:
        if insufficient:
            state = "insufficient evidence"
        elif reasons:
            state = "unqualified"
        else:
            state = "qualified"
        return {"status": state, "reasons": _dedupe(reasons)}

    configurations = {
        "worker_legacy": status(worker_legacy),
        "adaptive_oneshot": status(adaptive_oneshot),
        "adaptive_worker": status(adaptive_worker),
        "combined": status(combined),
    }
    return {
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "scope": (
            "offline transport, renderer and recovery evidence; no task-quality claim"
            + (
                f" (historical replay of {historical}: not a qualification of the current checkout)"
                if historical
                else ""
            )
        ),
        "configurations": configurations,
        "reasons": _dedupe(combined),
        "defaults_changed": False,
    }


def _ledger_problems(ledger: Any, policy: dict[str, Any]) -> list[str]:
    """Spending is recomputed from the policy, never trusted from the report."""
    if not isinstance(ledger, list):
        return ["alpha ledger missing"]
    problems: list[str] = []
    seen: set[tuple[Any, Any]] = set()
    last_look: dict[str, int] = {}
    total = 0.0
    for entry in ledger:
        if not isinstance(entry, dict):
            problems.append("alpha ledger entry is not an object")
            continue
        cell = entry.get("cell")
        look = entry.get("look")
        delta = entry.get("delta")
        if not isinstance(cell, str) or cell not in policy["error_allocation"]:
            problems.append(f"alpha ledger names unsupported cell {cell!r}")
            continue
        if isinstance(look, bool) or not isinstance(look, int) or look <= 0:
            problems.append(f"alpha ledger has invalid look {look!r} for {cell}")
            continue
        if not _finite_number(delta):
            problems.append(f"alpha ledger has invalid delta {delta!r} for {cell} look {look}")
            continue
        if (cell, look) in seen:
            problems.append(f"alpha ledger repeats {cell} look {look}")
            continue
        expected_look = last_look.get(cell, 0) + 1
        if look != expected_look:
            problems.append(
                f"alpha ledger look {look} for {cell} out of sequence (expected {expected_look})"
            )
        last_look[cell] = look
        seen.add((cell, look))
        share = policy["error_allocation"][cell]
        expected = share * _spend_fraction(look)
        if float(delta) != expected:
            problems.append(f"alpha ledger delta for {cell} look {look} is not the policy spend")
        total += float(delta)
    if total > policy["family_alpha"] + 1e-12:
        problems.append(
            f"alpha ledger spends {total!r}, above family_alpha {policy['family_alpha']!r}"
        )
    return problems


def _attempt_key(attempt: dict[str, Any]) -> tuple[str, int, str, str | int | None] | None:
    workload = attempt.get("workload")
    block = attempt.get("block")
    arm = attempt.get("arm")
    attempt_id = attempt.get("attempt_id")
    if not isinstance(workload, str) or not _count(block) or not isinstance(arm, str):
        return None
    if attempt_id is not None and (
        isinstance(attempt_id, bool) or not isinstance(attempt_id, (str, int))
    ):
        return None
    return (workload, block, arm, attempt_id)


def _resume_ledger_problems(
    resume: dict[str, Any], policy: dict[str, Any], blocks: dict[str, Any]
) -> list[str]:
    ledger_raw = resume.get("alpha_ledger")
    problems = _ledger_problems(ledger_raw, policy)
    if not isinstance(ledger_raw, list):
        return problems
    expected_looks: set[tuple[str, int]] = set()
    for workload in REQUIRED_WORKLOADS:
        raw = blocks.get(workload) or []
        if not raw:
            continue
        supported = [cell for cell in policy["supported_cells"] if _split_cell(cell)[0] == workload]
        if not supported:
            continue
        parsed = _parse_blocks(raw)
        for cell in supported:
            metric = _split_cell(cell)[1]
            decision = _cell_status(
                metric,
                parsed,
                policy["error_allocation"][cell],
                policy["baseline"],
                policy["candidate"],
            )
            for look in decision.get("looks") or []:
                expected_looks.add((cell, look["look"]))
    actual_looks = {
        (e.get("cell"), e.get("look"))
        for e in ledger_raw
        if isinstance(e, dict) and isinstance(e.get("cell"), str) and _count(e.get("look"))
    }
    missing_looks = sorted(expected_looks - actual_looks)
    if missing_looks:
        problems.append(f"alpha ledger missing {len(missing_looks)} expected look(s)")
    extra_looks = sorted(actual_looks - expected_looks)
    if extra_looks:
        problems.append(f"alpha ledger has {len(extra_looks)} unexpected extra look(s)")
    return problems


def _parse_attempts_budget(
    attempts_raw: Any,
) -> tuple[list[str], int, int, float]:
    """Validate and sum attempt records, returning (problems, requests, starts, wall)."""
    if attempts_raw is None:
        return [], 0, 0, 0.0
    if not isinstance(attempts_raw, list):
        return ["budget attempts section is malformed"], 0, 0, 0.0
    problems: list[str] = []
    requests = 0
    starts = 0
    wall = 0.0
    seen_attempts: set[tuple[Any, Any, Any, Any]] = set()
    for attempt in attempts_raw:
        if not isinstance(attempt, dict):
            problems.append("budget attempt entry is malformed")
            continue
        attempt_key = _attempt_key(attempt)
        if attempt_key is None:
            problems.append("budget attempt identity is malformed")
            continue
        if attempt_key in seen_attempts:
            problems.append(f"duplicate attempt record: {attempt_key}")
        seen_attempts.add(attempt_key)
        req = attempt.get("requests")
        st = attempt.get("process_starts")
        ws = attempt.get("wall_s", 0.0)
        if not _count(req) or not _count(st) or not _finite_number(ws) or ws < 0:
            problems.append("budget attempt counters are malformed")
            continue
        requests += req
        starts += st
        wall += ws
    return problems, requests, starts, wall


def _budget_problems(
    evidence: dict[str, Any], policy: dict[str, Any], blocks: dict[str, Any]
) -> list[str]:
    problems: list[str] = []
    budget = evidence.get("budget")
    caps = policy["cost_caps"]
    if not isinstance(budget, dict):
        return ["budget section missing"]
    used = budget.get("used")
    if not isinstance(used, dict):
        return ["budget used section missing"]
    allowed_used_keys = {"blocks", "requests", "process_starts", "wall_seconds"}
    extra_keys = sorted(set(used) - allowed_used_keys)
    if extra_keys:
        problems.append(f"budget used has unsupported keys: {', '.join(extra_keys)}")
    for used_key, cap_key in (
        ("requests", "max_requests"),
        ("process_starts", "max_process_starts"),
    ):
        value = used.get(used_key)
        if not _count(value):
            problems.append(f"budget used {used_key} is malformed")
        elif value > caps[cap_key]:
            problems.append(f"budget used {used_key} {value!r} exceeds cap {caps[cap_key]}")
    wall_value = used.get("wall_seconds")
    if not _finite_number(wall_value) or wall_value < 0:
        problems.append("budget used wall_seconds is malformed")
    elif wall_value > caps["max_wall_seconds"]:
        problems.append(
            f"budget used wall_seconds {wall_value!r} exceeds cap {caps['max_wall_seconds']}"
        )
    if not _count(used.get("blocks")):
        problems.append("budget used blocks is malformed")
    requests = 0
    starts = 0
    wall = 0.0
    total_blocks = 0
    for workload, raw in blocks.items():
        if isinstance(raw, list) and len(raw) > caps["max_blocks_per_cell"]:
            problems.append(f"{workload}: more blocks than the per-cell cap")
        for block in raw if isinstance(raw, list) else []:
            total_blocks += 1
            for arm in (block.get("arms") or {}).values():
                requests += arm.get("requests", 0) + arm.get("warmup_requests", 0)
                starts += arm.get("process_starts", 0)
                wall += arm.get("wall_s", 0.0)
    attempt_problems, attempt_req, attempt_starts, attempt_wall = _parse_attempts_budget(
        evidence.get("attempts")
    )
    problems.extend(attempt_problems)
    requests += attempt_req
    starts += attempt_starts
    wall += attempt_wall
    if used.get("blocks") != total_blocks:
        problems.append(
            f"budget blocks {used.get('blocks')!r} do not match raw blocks {total_blocks}"
        )
    if used.get("requests") != requests:
        problems.append(
            f"budget requests {used.get('requests')!r} do not match raw blocks {requests}"
        )
    if used.get("process_starts") != starts:
        problems.append(
            f"budget process_starts {used.get('process_starts')!r} do not match raw blocks {starts}"
        )
    if not _finite_number(used.get("wall_seconds")) or used["wall_seconds"] + 1e-9 < wall:
        problems.append("budget wall_seconds is below the measured arm wall time")
    return problems


def _resolve_reused_cell(
    cell: str,
    workload: str,
    entry: dict[str, Any],
    raw: list[dict[str, Any]],
    policy: dict[str, Any],
    evidence: dict[str, Any],
    *,
    expected_reuse_sha256: str | None = None,
    actual_reuse_sha256: str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Verify and recompute a tentatively reused cell, returning (cell_result, problems)."""
    metric = _split_cell(cell)[1]
    source_raw = entry.get("source_blocks") if isinstance(entry.get("source_blocks"), list) else raw
    if not source_raw:
        return (
            {
                "status": "UNPROVEN",
                "reason": "reused evidence source could not be verified",
                "reused": True,
            },
            [f"{cell}: reused evidence source could not be verified"],
        )
    source_problems = _blocks_problems(source_raw)
    if source_problems:
        return (
            {
                "status": "UNPROVEN",
                "reason": "malformed raw blocks",
                "reused": True,
            },
            [f"{workload}: {problem}" for problem in source_problems],
        )
    reuse_error = _verify_reused_cell(
        cell,
        workload,
        entry,
        source_raw,
        policy,
        evidence,
        expected_reuse_sha256=expected_reuse_sha256,
        actual_reuse_sha256=actual_reuse_sha256,
    )
    if reuse_error is not None:
        return (
            {
                "status": "UNPROVEN",
                "reason": reuse_error,
                "reused": True,
            },
            [f"{cell}: {reuse_error}"],
        )
    parsed_source = _parse_blocks(source_raw)
    recomputed_reuse = _cell_status(
        metric,
        parsed_source,
        policy["error_allocation"][cell],
        policy["baseline"],
        policy["candidate"],
    )
    recomputed_reuse["reused"] = True
    return recomputed_reuse, []


def _verify_reused_cell(
    cell: str,
    workload: str,
    entry: dict[str, Any],
    raw: list[dict[str, Any]],
    policy: dict[str, Any],
    evidence: dict[str, Any],
    *,
    expected_reuse_sha256: str | None = None,
    actual_reuse_sha256: str | None = None,
) -> str | None:
    """Return None when reused cell has positive independent verification, else reason."""
    expected = _declared_dependencies(entry.get("dependencies"), policy["invalidation_keys"])
    current = _declared_dependencies(
        _cell_dependencies(workload, policy), policy["invalidation_keys"]
    )
    if expected is None or current is None or expected != current:
        return "reused evidence does not match current dependencies"
    if not _nonempty(expected_reuse_sha256):
        return "reused evidence has no independent expected source digest"
    if not _nonempty(entry.get("original_revision")):
        return "reused evidence has no original revision"
    if not _nonempty(entry.get("source_evidence_sha256")):
        return "reused evidence has no source digest"
    manifest = entry.get("source_manifest")
    if not isinstance(manifest, dict):
        return "reused evidence source could not be verified"
    raw_digest = hashlib.sha256(_serialize_report(raw).encode()).hexdigest()
    if manifest.get("raw_blocks_sha256") != raw_digest:
        return "reused evidence raw artifact digest mismatch"
    if not _nonempty(actual_reuse_sha256) or actual_reuse_sha256 != expected_reuse_sha256:
        return "reused evidence independent source digest mismatch"
    if manifest.get("source_evidence_sha256") != entry.get("source_evidence_sha256"):
        return "reused evidence source digest mismatch"
    if manifest.get("original_revision") != entry.get("original_revision"):
        return "reused evidence revision mismatch"
    manifest_deps = _declared_dependencies(
        manifest.get("dependencies"), policy["invalidation_keys"]
    )
    if manifest_deps is None or manifest_deps != current:
        return "reused evidence manifest dependencies mismatch"
    expected_versions = (
        evidence.get("versions") if isinstance(evidence.get("versions"), dict) else _versions()
    )
    if manifest.get("versions") != expected_versions:
        return "reused evidence versions mismatch"
    if manifest.get("policy_sha256") != policy_digest(policy):
        return "reused evidence policy mismatch"
    if manifest.get("oracle") != policy.get("oracle"):
        return "reused evidence oracle mismatch"
    covered = manifest.get("covered_cells")
    if manifest.get("workload") != workload or not isinstance(covered, list) or cell not in covered:
        return "reused evidence coverage mismatch"
    return None


def _sequential_performance(
    evidence: dict[str, Any],
    policy: dict[str, Any] | None,
    *,
    expected_reuse_sha256: str | None = None,
    actual_reuse_sha256: str | None = None,
) -> dict[str, Any]:
    """Recompute every performance cell from raw blocks and the supplied policy."""
    if policy is None:
        return {
            "status": "UNPROVEN",
            "cells": {},
            "reasons": ["policy not supplied: no performance claim can be established"],
        }
    problems: list[str] = []
    cells: dict[str, dict[str, Any]] = {}
    expected_looks: set[tuple[str, int]] = set()
    raw_blocks = evidence.get("blocks")
    recorded = evidence.get("cells")
    if not isinstance(raw_blocks, dict):
        raw_blocks = {}
    if not isinstance(recorded, dict):
        problems.append("cells section missing")
        recorded = {}

    for workload in REQUIRED_WORKLOADS:
        supported = [cell for cell in policy["supported_cells"] if _split_cell(cell)[0] == workload]
        if not supported:
            continue
        raw = raw_blocks.get(workload, [])
        reused_cells: dict[str, dict[str, Any]] = {}
        remaining_supported: list[str] = []
        for cell in supported:
            metric = _split_cell(cell)[1]
            entry = (recorded.get(workload) or {}).get(metric)
            if isinstance(entry, dict) and entry.get("reused") is True:
                reused_cells[cell] = entry
            else:
                remaining_supported.append(cell)

        for cell, entry in reused_cells.items():
            cell_result, reuse_problems = _resolve_reused_cell(
                cell,
                workload,
                entry,
                raw,
                policy,
                evidence,
                expected_reuse_sha256=expected_reuse_sha256,
                actual_reuse_sha256=actual_reuse_sha256,
            )
            problems.extend(reuse_problems)
            cells[cell] = cell_result

        if not remaining_supported:
            continue
        if not raw:
            for cell in remaining_supported:
                cells[cell] = {"status": "UNPROVEN", "reason": "no blocks collected"}
            continue
        block_problems = _blocks_problems(raw)
        parsed = _parse_blocks(raw) if not block_problems else []
        for cell in remaining_supported:
            metric = _split_cell(cell)[1]
            entry = (recorded.get(workload) or {}).get(metric)
            if not isinstance(entry, dict):
                problems.append(f"{cell}: recorded decision missing")
                cells[cell] = {"status": "UNPROVEN", "reason": "no recorded decision"}
                continue
            if block_problems:
                problems.extend(f"{workload}: {problem}" for problem in block_problems)
                cells[cell] = {"status": "UNPROVEN", "reason": "malformed raw blocks"}
                continue
            if entry.get("reused") is True:
                reuse_error = _verify_reused_cell(cell, workload, entry, raw, policy, evidence)
                if reuse_error is not None:
                    problems.append(f"{cell}: {reuse_error}")
                    cells[cell] = {
                        "status": "UNPROVEN",
                        "reason": reuse_error,
                        "reused": True,
                    }
                    continue
                recomputed_reuse = _cell_status(
                    metric,
                    parsed,
                    policy["error_allocation"][cell],
                    policy["baseline"],
                    policy["candidate"],
                )
                recomputed_reuse["reused"] = True
                cells[cell] = recomputed_reuse
                continue
            if entry.get("unreachable") is True:
                if metric != "p95_ratio":
                    problems.append(f"{cell}: metric cannot be marked unreachable")
                    cells[cell] = {"status": "UNPROVEN", "reason": "invalid unreachable metric"}
                    continue
                min_p95_blocks = _minimum_blocks_for_finite_p95(policy["error_allocation"][cell])
                if policy["cost_caps"]["max_blocks_per_cell"] >= min_p95_blocks:
                    problems.append(f"{cell}: p95_ratio is reachable under policy cost_caps")
                    cells[cell] = {
                        "status": "UNPROVEN",
                        "reason": "p95_ratio is reachable under policy cost_caps",
                    }
                    continue
                if (
                    entry.get("status") != "UNPROVEN"
                    or entry.get("looks") != []
                    or entry.get("spent_alpha") != 0.0
                    or not _nonempty(entry.get("reason"))
                ):
                    problems.append(f"{cell}: malformed deferred unreachable decision")
                cells[cell] = {
                    "status": "UNPROVEN",
                    "reason": str(entry.get("reason") or "metric unreachable"),
                }
                continue
            recomputed = _cell_status(
                metric,
                parsed,
                policy["error_allocation"][cell],
                policy["baseline"],
                policy["candidate"],
            )
            for look_item in recomputed.get("looks") or []:
                expected_looks.add((cell, int(look_item["look"])))
            if any(
                entry.get(key) != recomputed[key]
                for key in ("status", "reason", "looks", "spent_alpha")
            ):
                problems.append(f"{cell}: recorded decision does not match raw evidence")
            cells[cell] = {
                "status": recomputed["status"],
                "reason": recomputed["reason"],
            }

    for cell in performance_cells():
        if cell not in cells:
            cells[cell] = {
                "status": "UNPROVEN",
                "reason": "no policy allocation for this required cell",
            }

    problems.extend(_ledger_problems(evidence.get("alpha_ledger"), policy))
    ledger_raw = evidence.get("alpha_ledger")
    if isinstance(ledger_raw, list):
        actual_looks = {
            (e.get("cell"), e.get("look"))
            for e in ledger_raw
            if isinstance(e, dict) and isinstance(e.get("cell"), str) and _count(e.get("look"))
        }
        missing_looks = sorted(expected_looks - actual_looks)
        if missing_looks:
            problems.append(f"alpha ledger missing {len(missing_looks)} expected look(s)")
        extra_looks = sorted(actual_looks - expected_looks)
        if extra_looks:
            problems.append(f"alpha ledger has {len(extra_looks)} unexpected extra look(s)")
    problems.extend(_budget_problems(evidence, policy, raw_blocks))
    sustained_raw = evidence.get("sustained_run")
    sustained_missing = (
        not isinstance(sustained_raw, dict)
        or not sustained_raw
        or not _count(sustained_raw.get("requests"))
        or sustained_raw.get("requests", 0) < MIN_SUSTAINED_REQUESTS
    )

    status = "UNPROVEN"
    if any(cell["status"] == "FAIL" for cell in cells.values()) or problems:
        status = "FAIL"
    elif all(cell["status"] == "PASS" for cell in cells.values()) and not sustained_missing:
        status = "PASS"
    reasons = [
        f"{cell}: {decision.get('reason', decision['status'])}"
        for cell, decision in sorted(cells.items())
        if decision["status"] != "PASS"
    ]
    if sustained_missing:
        reasons.append("sustained resource exposure not measured")
    return {
        "status": status,
        "cells": cells,
        "reasons": _dedupe(problems + reasons),
        "problems": _dedupe(problems),
        "alpha_spent": sum(
            float(entry.get("delta", 0.0))
            for entry in evidence.get("alpha_ledger") or []
            if isinstance(entry, dict)
        ),
        "policy_id": policy["policy_id"],
        "policy_sha256": policy_digest(policy),
    }


def _qualify_v3(
    evidence: dict[str, Any],
    *,
    policy: dict[str, Any] | None,
    context: dict[str, Any] | None,
    quick: bool,
    expected_reuse_sha256: str | None = None,
    actual_reuse_sha256: str | None = None,
) -> dict[str, Any]:
    """Qualify versioned sequential evidence; legacy reports never reach here."""
    view = {
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "kind": "worker-paired-benchmark",
        "evidence_kind": evidence.get("evidence_kind"),
        "versions": evidence.get("versions"),
        "input_bytes": evidence.get("input_bytes"),
        "workloads": evidence.get("workloads"),
        "renderer_paired": evidence.get("renderer_paired"),
        "renderer_matrix": evidence.get("renderer_matrix"),
        "mixed_burst": evidence.get("mixed_burst"),
        "context_tables": evidence.get("context_tables"),
        "hook_runs": evidence.get("hook_runs"),
        "sustained_run": evidence.get("sustained_run"),
    }
    performance = _sequential_performance(
        evidence,
        policy,
        expected_reuse_sha256=expected_reuse_sha256,
        actual_reuse_sha256=actual_reuse_sha256,
    )
    result = _qualify(
        view,
        quick=quick,
        context=context,
        performance=performance,
        require_workloads=True,
        extra_insufficient=_dependency_problems(evidence.get("dependencies"), policy),
    )
    result["performance"] = performance
    result["evidence"] = {
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "kind": evidence.get("kind"),
        "decision_id": evidence.get("decision_id"),
    }
    return result


def _dedupe(reasons: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for reason in reasons:
        seen.setdefault(reason, None)
    return list(seen)


def qualification_reasons(
    report: dict[str, Any],
    *,
    quick: bool = False,
    policy: dict[str, Any] | None = None,
) -> list[str]:
    """Flattened reasons from the versioned qualification report."""
    return qualification(report, quick=quick, policy=policy)["reasons"]


def verdict_exit_code(qualification_report: dict[str, Any], *, quick: bool) -> int:
    """CLI verdict: a data-collection run is 0; a full run must be fully qualified.

    A report that is printed but not qualified can never look like success to a
    caller that only inspects the exit status.
    """
    if quick:
        return 0
    configurations = qualification_report.get("configurations")
    if not isinstance(configurations, dict):
        return 1
    combined = configurations.get("combined")
    if not isinstance(combined, dict):
        return 1
    return 0 if combined.get("status") == "qualified" else 1


def _hook_runs(
    work: Path,
    ws: Path,
    python: str,
    data: dict[str, str],
    wrapper_log: Path,
    cache: dict[str, bytes | None],
) -> dict[str, Any]:
    """One real run per hook generation: V2 execute.after and V1 tool.execute.after."""
    text = data["nested_data"]
    results: dict[str, Any] = {}
    for hook in REQUIRED_HOOKS:
        run = _run_bridge(
            work,
            ws,
            python,
            "oneshot",
            [text] * 3,
            warmup=1,
            concurrency=1,
            wrapper_log=wrapper_log,
            adaptive=True,
            phase="hook_runs",
            workload="nested_data",
            trial=0,
            hook=hook,
        )
        _verify_run(
            ws,
            run,
            [text] * 3,
            lambda record: _intended_action("nested_data", record["renderer"]),
            cache=cache,
        )
        results[hook] = _summarize(_merge([run]))
    return results


def _serialize_report(report: dict[str, Any]) -> str:
    """The one real writer; the reader is json.loads (tested as a round trip)."""
    return json.dumps(report, indent=2, sort_keys=True)


def _load_artifact(path: str | None) -> dict[str, Any] | None:
    if path is None:
        return None
    try:
        value = json.loads(Path(path).read_text())
    except (OSError, json.JSONDecodeError):
        return None
    return value if isinstance(value, dict) else None


def _policy_file(
    path: str | None,
    *,
    decision: dict[str, Any] | None = None,
    authorized_digests: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    mode: str = "plan",
) -> tuple[dict[str, Any] | None, list[str]]:
    if decision is not None and authorized_digests is not None:
        return None, [
            "ambiguous policy authorization: both decision and authorized_digests provided"
        ]
    if path is None:
        return None, ["no policy supplied (--policy)"]
    data = _load_artifact(path)
    if data is None:
        return None, [f"policy unavailable or not an object: {path}"]
    policy, errors = validate_policy(data)
    if policy is None or errors:
        return None, errors
    if authorized_digests is not None:
        if policy_digest(policy) not in authorized_digests:
            return None, ["policy is not authorized by an operator decision"]
        return policy, []
    if decision is None:
        return None, ["policy is not authorized by an operator decision"]
    auth_errors: list[str] = []
    if decision.get("allowed_policy_sha256") != policy_digest(policy):
        auth_errors.append("policy is not authorized by an operator decision")
    if decision.get("owner") != policy.get("decision_owner"):
        auth_errors.append("authorization owner does not match policy decision_owner")
    scope = decision.get("scope")
    if scope not in ("plan", "qualify") or (mode == "qualify" and scope != "qualify"):
        auth_errors.append("authorization scope does not permit this mode")
    head_bytes = _git_output("rev-parse", "HEAD")
    head = head_bytes.decode("utf-8", errors="replace").strip() if head_bytes else ""
    if not head or decision.get("candidate_revision") != head:
        auth_errors.append("authorization candidate_revision does not match HEAD")
    caps = decision.get("caps")
    cost_caps = policy.get("cost_caps")
    if (
        not isinstance(caps, dict)
        or not isinstance(cost_caps, dict)
        or set(caps.keys()) != set(cost_caps.keys())
        or any(not isinstance(v, int) or isinstance(v, bool) or v <= 0 for v in caps.values())
        or caps != cost_caps
    ):
        auth_errors.append("authorization caps do not match policy cost_caps")
    if auth_errors:
        return None, auth_errors
    return policy, []


def _decision_id(policy: dict[str, Any]) -> str:
    declared = {
        "policy_id": policy["policy_id"],
        "policy_sha256": policy_digest(policy),
        "family_alpha": policy["family_alpha"],
        "baseline": policy["baseline"],
        "candidate": policy["candidate"],
        "supported_cells": sorted(policy["supported_cells"]),
    }
    return hashlib.sha256(json.dumps(declared, sort_keys=True).encode()).hexdigest()


def _requests_per_run(workload: str) -> int:
    """Fixture size per workload; not a sample count."""
    return {"near_limit": 3, "large_unicode": 10}.get(workload, 20)


def _reusable_cells(
    previous: dict[str, Any] | None,
    policy: dict[str, Any],
    workload: str,
    supported: list[str],
) -> dict[str, dict[str, Any]]:
    if (
        not isinstance(previous, dict)
        or previous.get("schema_version") != EVIDENCE_SCHEMA_VERSION
        or previous.get("mode") != "qualify"
    ):
        return {}
    current = _declared_dependencies(
        _cell_dependencies(workload, policy), policy["invalidation_keys"]
    )
    reusable: dict[str, dict[str, Any]] = {}
    for cell in supported:
        metric = _split_cell(cell)[1]
        entry = ((previous.get("cells") or {}).get(workload) or {}).get(metric)
        if not isinstance(entry, dict) or entry.get("status") != "PASS":
            continue
        original = _declared_dependencies(entry.get("dependencies"), policy["invalidation_keys"])
        if original is not None and current is not None and original == current:
            reusable[cell] = entry
    return reusable


def _environment_control_problems(policy: dict[str, Any]) -> list[str]:
    """A declared control is enforced, never assumed."""
    problems: list[str] = []
    for name, expected in sorted(policy["environment_controls"].items()):
        actual = os.environ.get(name)
        if expected == "unset":
            if actual is not None:
                problems.append(f"environment control {name} must be unset")
        elif actual != expected:
            problems.append(
                f"environment control {name} is {actual!r}, policy requires {expected!r}"
            )
    return problems


def _budget_stop(budget: dict[str, Any], requests: int, starts: int) -> str | None:
    if time.monotonic() >= budget["deadline"]:
        return "monotonic deadline reached"
    if budget["used"]["requests"] + requests > budget["declared"]["max_requests"]:
        return "request budget exhausted"
    if budget["used"]["process_starts"] + starts > budget["declared"]["max_process_starts"]:
        return "process-start budget exhausted"
    return None


def _expected_costs(policy: dict[str, Any] | None) -> dict[str, Any]:
    if policy is None:
        return {"provenance": "unknown: no validated policy", "per_workload_upper": {}}
    per_workload: dict[str, Any] = {}
    for workload in REQUIRED_WORKLOADS:
        if not any(_split_cell(cell)[0] == workload for cell in policy["supported_cells"]):
            continue
        per_run = _requests_per_run(workload)
        blocks = policy["cost_caps"]["max_blocks_per_cell"]
        per_workload[workload] = {
            "blocks_upper": blocks,
            "requests_upper": blocks * 2 * (1 + per_run),
            "process_starts_upper": blocks * 2 * (2 + per_run),
        }
    return {
        "provenance": "worst case from the policy cost caps; a budget, not a promise",
        "per_workload_upper": per_workload,
        "wall_seconds_cap": policy["cost_caps"]["max_wall_seconds"],
    }


def _plan_performance(policy: dict[str, Any] | None) -> dict[str, Any]:
    """Plan mode collects nothing, so every performance cell is UNPROVEN."""
    cells = {
        metric: {"status": "UNPROVEN", "reason": "no sequential evidence was collected"}
        for metric in PERFORMANCE_METRICS
    }
    if policy is not None:
        shares = [
            policy["error_allocation"][cell]
            for cell in policy["supported_cells"]
            if _split_cell(cell)[1] == "p95_ratio"
        ]
        if shares:
            minimum = _minimum_blocks_for_finite_p95(min(shares))
            cap = policy["cost_caps"]["max_blocks_per_cell"]
            if minimum is not None and minimum > cap:
                cells["p95_ratio"]["reason"] = (
                    f"upper p95 rank unreachable: ~{minimum} blocks at the smallest "
                    f"alpha share; cap {cap}"
                )
    cells["sustained_run"] = {
        "status": "UNPROVEN",
        "reason": "not run in plan mode: a distinct 200-request exposure contract",
    }
    return {"claim_status": "UNPROVEN", "cells": cells}


def _deferred_work(policy: dict[str, Any] | None) -> list[str]:
    if policy is None:
        return ["all performance work: no validated policy supplies risks or budgets"]
    deferred: list[str] = []
    for cell in performance_cells():
        if cell not in policy["supported_cells"]:
            deferred.append(f"{cell}: no policy allocation, remains UNPROVEN")
    for cell in policy["supported_cells"]:
        if _split_cell(cell)[1] != "p95_ratio":
            continue
        minimum = _minimum_blocks_for_finite_p95(policy["error_allocation"][cell])
        cap = policy["cost_caps"]["max_blocks_per_cell"]
        if minimum is not None and minimum > cap:
            deferred.append(
                f"{cell}: upper p95 rank unreachable (~{minimum} blocks at this alpha "
                f"share; cap {cap}), so no run is started for it"
            )
    deferred.append(
        "sustained 200-request exposure: a distinct resource contract, only when "
        "invalidated and affordable"
    )
    deferred.append(
        "full renderer matrix, both mixed orders and hook generations: required for "
        "a complete release decision, not for plan or smoke"
    )
    return deferred


def _build_plan(
    policy: dict[str, Any] | None,
    policy_problems: list[str],
    previous: dict[str, Any] | None,
    previous_path: str | None,
    policy_path: str | None = None,
) -> dict[str, Any]:
    changed: list[str] = []
    status = _git_output("status", "--porcelain", "-uall", "-z")
    for entry in (status or b"").split(b"\0"):
        if len(entry) > 3:
            changed.append(os.fsdecode(entry[3:]))
    reusable: list[dict[str, Any]] = []
    invalidated: list[dict[str, Any]] = []
    if policy is None:
        invalidated.append(
            {"evidence": previous_path or "previous", "reasons": ["no validated policy"]}
        )
    elif previous is None:
        invalidated.append(
            {
                "evidence": previous_path or "previous",
                "reasons": ["no prior sequential evidence artifact supplied"],
            }
        )
    elif previous.get("schema_version") != EVIDENCE_SCHEMA_VERSION:
        invalidated.append(
            {
                "evidence": previous_path or "previous",
                "reasons": [
                    f"schema {previous.get('schema_version')!r} has no reusable dependency identity"
                ],
            }
        )
    else:
        for workload in REQUIRED_WORKLOADS:
            supported = [
                cell for cell in policy["supported_cells"] if _split_cell(cell)[0] == workload
            ]
            reusable_cells = _reusable_cells(previous, policy, workload, supported)
            for cell in supported:
                if cell in reusable_cells:
                    reusable.append(
                        {
                            "cell": cell,
                            "evidence": previous.get("decision_id"),
                            "original_revision": reusable_cells[cell].get("original_revision"),
                            "rationale": "all declared dependencies unchanged",
                        }
                    )
                    continue
                entry = ((previous.get("cells") or {}).get(workload) or {}).get(
                    _split_cell(cell)[1]
                ) or {}
                original = _declared_dependencies(
                    entry.get("dependencies"), policy["invalidation_keys"]
                )
                current = _declared_dependencies(
                    _cell_dependencies(workload, policy), policy["invalidation_keys"]
                )
                if original is None or current is None:
                    reasons = ["no dependency identity in the prior evidence"]
                else:
                    reasons = [
                        f"changed {key}"
                        for key in policy["invalidation_keys"]
                        if original.get(key) != current.get(key)
                    ]
                if entry.get("status") != "PASS":
                    reasons.append(
                        f"prior status {entry.get('status', 'absent')} is not reusable PASS"
                    )
                invalidated.append({"cell": cell, "reasons": reasons or ["not reusable"]})
    return {
        "kind": "worker-paired-plan",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "mode": "plan",
        "benchmark_subprocesses_started": 0,
        "versions": _versions(),
        "dependencies": _dependency_identity(policy),
        "policy": {
            "path": policy_path,
            "id": policy["policy_id"] if policy else None,
            "sha256": policy_digest(policy) if policy else None,
            "valid": policy is not None,
            "problems": policy_problems,
        },
        "changed_paths": sorted(set(changed)),
        "affected_claims": [
            "C6 performance thresholds",
            "C7 live readiness and provider cost (blocked: no live authorization)",
        ],
        "affected_cells": performance_cells()
        + ["sustained_run"]
        + [f"mixed_burst/{scenario}" for scenario in REQUIRED_MIXED_SCENARIOS],
        "reusable_evidence": reusable,
        "invalidated_evidence": invalidated,
        "performance": _plan_performance(policy),
        "expected_costs": _expected_costs(policy),
        "budgets": policy["cost_caps"] if policy else "undeclared (no validated policy)",
        "deferred_work": _deferred_work(policy),
    }


def _collect_smoke(
    work: Path,
    ws: Path,
    python: str,
    data: dict[str, str],
    wrapper_log: Path,
    cache: dict[str, bytes | None],
    workload: str,
) -> dict[str, Any]:
    """One explicit functional comparison; no statistical claim."""
    text = data[workload]
    inputs = [text]
    started = time.monotonic()
    arms: dict[str, Any] = {}
    for transport in ("oneshot", "worker"):
        run = _run_bridge(
            work,
            ws,
            python,
            transport,
            inputs,
            warmup=0,
            concurrency=1,
            wrapper_log=wrapper_log,
            phase="smoke",
            workload=workload,
            trial=0,
        )
        _verify_run(
            ws,
            run,
            inputs,
            lambda record: _intended_action(workload, record["renderer"]),
            cache=cache,
        )
        arms[transport] = _summarize(_merge([run]))
    return {
        "kind": "worker-paired-smoke",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "mode": "smoke",
        "evidence_kind": "measured",
        "nonqualifying": True,
        "reason": "wiring check only: one request per arm, no statistical claim",
        "workload": workload,
        "invocation": (
            f"uv run python benchmarks/worker_paired.py --mode smoke --workload {workload} --json"
        ),
        "versions": _versions(),
        "dependencies": _cell_dependencies(workload, None),
        "requests": {
            "measured": sum(arm["requests"] for arm in arms.values()),
            "warmup": 0,
        },
        "process_starts": sum(arm["process_starts"] for arm in arms.values()),
        "wall_seconds": round(time.monotonic() - started, 3),
        "arms": arms,
    }


def _parse_resume_state(
    resume: dict[str, Any],
    policy: dict[str, Any],
    caps: dict[str, Any],
) -> tuple[
    dict[str, Any],
    dict[str, list[dict[str, Any]]],
    dict[str, dict[str, Any]],
    list[dict[str, Any]],
    list[str],
    list[dict[str, Any]],
]:
    """Validate and extract resumed checkpoint state, distinguishing terminal zero-work."""
    resumed_budget = resume.get("budget")
    if not isinstance(resumed_budget, dict) or not isinstance(resumed_budget.get("used"), dict):
        raise ValueError("invalid resumed budget section")
    resumed_used = resumed_budget["used"]
    for key in ("blocks", "requests", "process_starts"):
        val = resumed_used.get(key)
        if not _count(val):
            raise ValueError(f"invalid resumed budget counter {key}: {val!r}")
    wall_val = resumed_used.get("wall_seconds")
    if not _finite_number(wall_val) or wall_val < 0:
        raise ValueError(f"invalid resumed budget counter wall_seconds: {wall_val!r}")
    blocks = {name: list(raw) for name, raw in (resume.get("blocks") or {}).items()}
    cells = {name: dict(entries) for name, entries in (resume.get("cells") or {}).items()}
    reuse = list(resume.get("reuse") or [])
    failures = list(resume.get("failures") or [])
    attempts = list(resume.get("attempts") or [])
    total_resumed_blocks = sum(len(v) for v in blocks.values())
    if resumed_used["blocks"] != total_resumed_blocks:
        raise ValueError(
            f"inconsistent resumed blocks: {resumed_used['blocks']} != {total_resumed_blocks}"
        )
    resume_errors = _budget_problems(resume, policy, blocks)
    if resume_errors:
        raise ValueError(f"invalid resumed checkpoint: {'; '.join(resume_errors)}")
    max_wall = float(caps["max_wall_seconds"])
    used_wall = float(resumed_used["wall_seconds"])
    is_minimal_terminal = (
        resumed_used["blocks"] == 0
        and resumed_used["requests"] == 0
        and resumed_used["process_starts"] == 0
        and total_resumed_blocks == 0
        and not attempts
        and used_wall >= max_wall
    )
    result = (dict(resumed_used), blocks, cells, reuse, failures, attempts)
    if is_minimal_terminal:
        return result
    ledger_errors = _resume_ledger_problems(resume, policy, blocks)
    if ledger_errors:
        raise ValueError(f"invalid resumed alpha_ledger: {'; '.join(ledger_errors)}")
    return result


def _settle_arm_attempt(
    budget: dict[str, Any],
    attempts: list[dict[str, Any]],
    *,
    workload: str,
    block_index: int,
    transport: str,
    attempt_id: str,
    arm_start: float,
    arm_requests: int,
    arm_starts: int,
    run: dict[str, Any] | None,
    aborted: str | None,
) -> None:
    """Reconcile a dispatched arm attempt in budget and attempt history."""
    arm_wall = max(0.0, time.monotonic() - arm_start)
    budget["used"]["wall_seconds"] += arm_wall
    if run is None:
        budget["used"]["requests"] += arm_requests
        budget["used"]["process_starts"] += arm_starts
        attempts.append(
            {
                "workload": workload,
                "block": block_index,
                "arm": transport,
                "attempt_id": attempt_id,
                "status": "failed",
                "requests": arm_requests,
                "process_starts": arm_starts,
                "wall_s": arm_wall,
            }
        )
        return
    req_count = len(run.get("records", []))
    starts = int(run.get("process_starts", arm_starts))
    budget["used"]["requests"] += req_count
    budget["used"]["process_starts"] += starts
    if aborted is not None:
        attempts.append(
            {
                "workload": workload,
                "block": block_index,
                "arm": transport,
                "attempt_id": attempt_id,
                "status": "verification_failed",
                "requests": req_count,
                "process_starts": starts,
                "wall_s": arm_wall,
            }
        )


def _collect_sequential(
    work: Path,
    ws: Path,
    python: str,
    data: dict[str, str],
    wrapper_log: Path,
    cache: dict[str, bytes | None],
    policy: dict[str, Any],
    previous: dict[str, Any] | None,
    resume: dict[str, Any] | None,
) -> dict[str, Any]:
    caps = policy["cost_caps"]
    budget: dict[str, Any] = {
        "declared": caps,
        "used": {"blocks": 0, "requests": 0, "process_starts": 0, "wall_seconds": 0.0},
        "deadline_seconds": caps["max_wall_seconds"],
    }
    blocks: dict[str, list[dict[str, Any]]] = {}
    cells: dict[str, dict[str, Any]] = {}
    reuse: list[dict[str, Any]] = []
    stop: dict[str, str] = {}
    failures: list[str] = []
    attempts: list[dict[str, Any]] = []
    if resume is not None:
        budget["used"], blocks, cells, reuse, failures, attempts = _parse_resume_state(
            resume, policy, caps
        )
    max_wall = float(caps["max_wall_seconds"])
    used_wall = float(budget["used"]["wall_seconds"])
    remaining_wall = max(0.0, max_wall - used_wall)
    budget["deadline"] = time.monotonic() + remaining_wall
    previous_sha256 = (
        hashlib.sha256(_serialize_report(previous).encode()).hexdigest()
        if isinstance(previous, dict)
        else None
    )

    for workload in REQUIRED_WORKLOADS:
        supported = [cell for cell in policy["supported_cells"] if _split_cell(cell)[0] == workload]
        if not supported:
            stop[workload] = "no policy allocation"
            continue
        current = cells.setdefault(workload, {})
        prev_blocks = (
            ((previous.get("blocks") or {}).get(workload) or [])
            if isinstance(previous, dict)
            else []
        )
        for cell, entry in _reusable_cells(previous, policy, workload, supported).items():
            metric = _split_cell(cell)[1]
            if (current.get(metric) or {}).get("status") == "PASS":
                continue
            current[metric] = {
                "status": "PASS",
                "reason": "reused evidence for unchanged dependencies",
                "looks": [],
                "spent_alpha": 0.0,
                "reused": True,
                "dependencies": entry.get("dependencies"),
                "original_revision": entry.get("original_revision"),
                "source_evidence_sha256": entry.get("source_evidence_sha256"),
                "actual_source_evidence_sha256": previous_sha256,
                "source_blocks": list(prev_blocks),
                "source_manifest": entry.get("source_manifest"),
            }
            reuse.append(
                {
                    "cell": cell,
                    "original_revision": entry.get("original_revision"),
                    "rationale": "all declared dependencies unchanged",
                }
            )

        # A resumed cell is recomputed from its raw blocks; a recorded
        # UNPROVEN look is not terminal by itself.
        recorded_blocks = blocks.get(workload) or []
        if recorded_blocks:
            parsed_resume = _parse_blocks(recorded_blocks)
            for cell in supported:
                metric = _split_cell(cell)[1]
                entry = current.get(metric) or {}
                if entry.get("reused") or entry.get("status") in ("PASS", "FAIL"):
                    continue
                decision = _cell_status(
                    metric,
                    parsed_resume,
                    policy["error_allocation"][cell],
                    policy["baseline"],
                    policy["candidate"],
                )
                decision["dependencies"] = _cell_dependencies(workload, policy)
                current[metric] = decision

        active = [
            cell
            for cell in supported
            if (current.get(_split_cell(cell)[1]) or {}).get("status") not in ("PASS", "FAIL")
            and not (current.get(_split_cell(cell)[1]) or {}).get("unreachable")
        ]
        reachable: list[str] = []
        for cell in active:
            metric = _split_cell(cell)[1]
            if metric == "p95_ratio":
                minimum = _minimum_blocks_for_finite_p95(policy["error_allocation"][cell])
                if minimum is not None and minimum > caps["max_blocks_per_cell"]:
                    current[metric] = {
                        "status": "UNPROVEN",
                        "unreachable": True,
                        "reason": (
                            f"upper p95 rank unreachable: ~{minimum} blocks needed at this "
                            f"alpha share; cap {caps['max_blocks_per_cell']}"
                        ),
                        "looks": [],
                        "spent_alpha": 0.0,
                    }
                    continue
            reachable.append(cell)
        active = reachable
        if not active:
            stop.setdefault(workload, "no reachable unresolved cell")
            continue

        per_run = _requests_per_run(workload)
        inputs = [data[workload]] * per_run
        cell_dependencies = _cell_dependencies(workload, policy)
        collected = blocks.setdefault(workload, [])
        while len(collected) < caps["max_blocks_per_cell"]:
            reserve_requests = 2 * (1 + per_run)
            reserve_starts = 2 * (2 + per_run)
            reason = _budget_stop(budget, reserve_requests, reserve_starts)
            if reason:
                stop[workload] = reason
                break
            index = len(collected)
            order = ["oneshot", "worker"] if index % 2 == 0 else ["worker", "oneshot"]
            arms: dict[str, Any] = {}
            aborted = None
            for transport in order:
                arm_requests = 1 + per_run
                arm_starts = 2 + per_run
                arm_stop = _budget_stop(budget, arm_requests, arm_starts)
                if arm_stop:
                    aborted = f"{transport}: {arm_stop}"
                    break
                remaining = budget["deadline"] - time.monotonic()
                if remaining <= 0.0:
                    aborted = f"{transport}: monotonic deadline reached"
                    break
                attempt_id = f"{workload}:{index}:{transport}"
                arm_start = time.monotonic()
                run: dict[str, Any] | None = None
                try:
                    run = _run_bridge(
                        work,
                        ws,
                        python,
                        transport,
                        inputs,
                        warmup=1,
                        concurrency=1,
                        wrapper_log=wrapper_log,
                        phase="sequential",
                        workload=workload,
                        trial=index,
                        timeout=min(600.0, remaining),
                    )
                    _verify_run(
                        ws,
                        run,
                        inputs,
                        lambda record, name=workload: _intended_action(name, record["renderer"]),
                        cache=cache,
                    )
                except Exception as error:  # noqa: BLE001 - retained as a hard stop
                    aborted = f"{transport}: {error}"
                    break
                finally:
                    _settle_arm_attempt(
                        budget,
                        attempts,
                        workload=workload,
                        block_index=index,
                        transport=transport,
                        attempt_id=attempt_id,
                        arm_start=arm_start,
                        arm_requests=arm_requests,
                        arm_starts=arm_starts,
                        run=run,
                        aborted=aborted,
                    )
                records = [record for record in run["records"] if not record.get("warmup")]
                arms[transport] = {
                    "samples": [record["latencyMs"] for record in records],
                    "requests": len(records),
                    "warmup_requests": sum(1 for record in run["records"] if record.get("warmup")),
                    "unchanged": sum(1 for record in records if not record.get("changed")),
                    "failures": sum(1 for record in records if record.get("outcome") != "success"),
                    "process_starts": run["process_starts"],
                    "wall_s": run["wall_s"],
                }
            if aborted is not None:
                for done_arm, arm_data in arms.items():
                    attempts.append(
                        {
                            "workload": workload,
                            "block": index,
                            "arm": done_arm,
                            "attempt_id": f"{workload}:{index}:{done_arm}",
                            "status": "partial_block",
                            "requests": arm_data["requests"] + arm_data["warmup_requests"],
                            "process_starts": arm_data["process_starts"],
                            "wall_s": arm_data["wall_s"],
                        }
                    )
                failures.append(f"{workload}/{aborted}")
                stop[workload] = "integrity failure retained; no retry"
                break
            collected.append(
                {
                    "block": index,
                    "order": order,
                    "arms": arms,
                    "representative_ordinal": _representative(index, per_run),
                }
            )
            budget["used"]["blocks"] += 1
            parsed = _parse_blocks(collected)
            still: list[str] = []
            for cell in active:
                metric = _split_cell(cell)[1]
                decision = _cell_status(
                    metric,
                    parsed,
                    policy["error_allocation"][cell],
                    policy["baseline"],
                    policy["candidate"],
                )
                decision["dependencies"] = cell_dependencies
                current[metric] = decision
                if decision["status"] not in ("PASS", "FAIL"):
                    still.append(cell)
            active = still
            if not active:
                stop[workload] = "all reachable cells resolved"
                break
        else:
            stop[workload] = "per-cell block cap reached"

    alpha_ledger = [
        {"cell": f"{workload}/{metric}", "look": look["look"], "delta": look["delta"]}
        for workload, metrics in sorted(cells.items())
        for metric, entry in sorted(metrics.items())
        for look in entry.get("looks") or []
    ]
    budget.pop("deadline", None)
    return {
        "blocks": blocks,
        "attempts": attempts,
        "cells": cells,
        "reuse": reuse,
        "stop": stop,
        "failures": failures,
        "alpha_ledger": alpha_ledger,
        "budget": budget,
    }


def _run_legacy(*, pairs: int, only: str | None) -> tuple[dict[str, Any], int]:
    """Explicit diagnostic override: the fixed-count matrix, no promotion."""
    python = sys.executable
    report: dict[str, Any] = {
        "kind": "worker-paired-benchmark",
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "evidence_kind": "measured",
        "diagnostic_only": True,
        "note": (
            "offline; no model request; latency measured through the real TS bridge; "
            "fixed-count diagnostic override, no promotion authority"
        ),
        "invocation": f"uv run python benchmarks/worker_paired.py --pairs {pairs}",
        "versions": _versions(),
        "pairs": pairs,
        "workloads": {},
        "wire_bytes": {},
        "renderer_paired": {},
        "renderer_matrix": {},
        "mixed_burst": {},
        "context_tables": {},
        "input_bytes": {},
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
        report["renderer_paired"] = _renderer_paired(ws, python, data)

        def intended_for(name: str) -> Callable[[dict[str, Any]], str]:
            return lambda record: _intended_action(name, record["renderer"])

        cache: dict[str, bytes | None] = {}
        for name, text in data.items():
            if only and name != only:
                continue
            requests_per_run = _requests_per_run(name)
            burst_requests = 8 if name == "near_limit" else 40
            inputs = [text] * requests_per_run
            arms: dict[str, list[dict[str, Any]]] = {"oneshot": [], "worker": []}
            for pair in range(pairs):
                order = ["oneshot", "worker"] if pair % 2 == 0 else ["worker", "oneshot"]
                for transport in order:
                    run = _run_bridge(
                        work,
                        ws,
                        python,
                        transport,
                        inputs,
                        warmup=1,
                        concurrency=1,
                        wrapper_log=wrapper_log,
                        phase="sequential",
                        workload=name,
                        trial=pair,
                    )
                    _verify_run(ws, run, inputs, intended_for(name), cache=cache)
                    arms[transport].append(run)
            summary = {arm: _summarize(_merge(merged)) for arm, merged in arms.items()}
            burst: dict[str, Any] = {}
            for transport in ("oneshot", "worker"):
                burst_inputs = [text] * burst_requests
                run = _run_bridge(
                    work,
                    ws,
                    python,
                    transport,
                    burst_inputs,
                    warmup=8 if burst_requests >= 40 else 1,
                    concurrency=8,
                    wrapper_log=wrapper_log,
                    phase="burst",
                    workload=name,
                    trial=0,
                )
                _verify_run(ws, run, burst_inputs, intended_for(name), cache=cache)
                burst[transport] = _summarize(_merge([run]))
            report["workloads"][name] = {"sequential": summary, "burst": burst}
            report["input_bytes"][name] = len(text.encode())
            payload = {
                "tool": "bash",
                "command": "pytest -v",
                "output": text,
                "status": "success",
                "exit_code": 0,
                "snapshot_original": True,
            }
            report["wire_bytes"][name] = _measure_wire_bytes(ws, python, payload)

        report["renderer_matrix"] = _bridge_renderer_matrix(
            work, ws, python, data, wrapper_log, cache
        )
        report["mixed_burst"] = _mixed_oversized_burst(work, ws, python, data, wrapper_log, cache)
        report["context_tables"] = _context_tables(tmp, python)
        report["hook_runs"] = _hook_runs(work, ws, python, data, wrapper_log, cache)

        sustained_inputs = [data["verbose_test_failure"]] * 200
        leak = _run_bridge(
            work,
            ws,
            python,
            "worker",
            sustained_inputs,
            warmup=0,
            concurrency=1,
            wrapper_log=wrapper_log,
            phase="sustained",
            workload="sustained",
            trial=0,
        )
        _verify_run(
            ws,
            leak,
            sustained_inputs,
            intended_for("verbose_test_failure"),
            cache=cache,
        )
        leak_summary = _summarize(_merge([leak]))
        report["sustained_run"] = {
            **leak_summary,
            "process_starts": leak["process_starts"],
            "peak_rss_kb": leak["peak_rss_kb"],
            "rss_growth_kb": leak["rss_growth_kb"],
        }

    report["qualification"] = qualification(report)
    return report, verdict_exit_code(report["qualification"], quick=False)


def _text_summary(value: dict[str, Any]) -> str:
    kind = value.get("kind")
    if kind == "worker-paired-plan":
        lines = [
            "plan (no benchmark subprocess started)",
            f"  affected cells: {len(value.get('affected_cells') or [])}",
            f"  reusable evidence: {len(value.get('reusable_evidence') or [])}",
            f"  invalidation records: {len(value.get('invalidated_evidence') or [])}",
            f"  budgets: {json.dumps(value.get('budgets'), sort_keys=True)}",
            "  deferred:",
        ]
        lines.extend(f"    - {item}" for item in value.get("deferred_work") or [])
        return "\n".join(lines)
    if kind == "worker-paired-smoke":
        lines = [f"smoke: {value.get('workload')} (nonqualifying wiring check)"]
        for name, summary in (value.get("arms") or {}).items():
            lines.append(
                f"  {name}: p50 {summary.get('p50_ms')} ms, p95 {summary.get('p95_ms')} ms, "
                f"requests {summary.get('requests')}, fallback {summary.get('fallback_rate')}"
            )
        lines.append(f"  requests counted: {json.dumps(value.get('requests'), sort_keys=True)}")
        lines.append(f"  process starts: {value.get('process_starts')}")
        return "\n".join(lines)
    performance = value.get("performance")
    if isinstance(performance, dict):
        lines = [
            f"performance: {performance.get('status')} (policy {performance.get('policy_id')})"
        ]
        lines.extend(f"  - {reason}" for reason in (performance.get("reasons") or [])[:12])
        return "\n".join(lines)
    return _serialize_report(value)


def _load_authorization(auth_path: Path | None) -> tuple[dict[str, Any] | None, list[str]]:
    """Load an explicit operator authorization decision external to any report."""
    if auth_path is None:
        return None, []
    try:
        raw = json.loads(auth_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        return None, [f"authorization file unreadable: {exc}"]
    if not isinstance(raw, dict):
        return None, ["authorization decision must be a JSON object"]
    required_str = ("owner", "scope", "candidate_revision", "allowed_policy_sha256")
    for field in required_str:
        if not _nonempty(raw.get(field)):
            return None, [f"authorization missing required field {field!r}"]
    return raw, []


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--mode", choices=("plan", "smoke", "qualify"), default=None)
    parser.add_argument("--policy", default=None, help="validated policy JSON (plan/qualify)")
    parser.add_argument("--workload", choices=REQUIRED_WORKLOADS, default=None)
    parser.add_argument(
        "--pairs",
        type=int,
        default=None,
        help="explicit fixed-count diagnostic override; no promotion authority",
    )
    parser.add_argument("--quick", action="store_true", help="deprecated bounded smoke alias")
    parser.add_argument("--resume", default=None, help="continue the same decision's ledger")
    parser.add_argument("--reuse-from", default=None, help="prior evidence for reuse analysis")
    parser.add_argument(
        "--authorization", type=Path, default=None, help="operator authorization decision JSON"
    )
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--only", default=None, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    if args.pairs is not None and args.pairs < 1:
        parser.error("--pairs must be a positive integer")
    if args.quick and (args.pairs is not None or args.mode not in (None, "smoke")):
        parser.error("--quick is a smoke alias; it conflicts with --pairs and other modes")
    if args.only is not None and args.pairs is None:
        parser.error("--only is only valid with the --pairs diagnostic mode")
    if args.pairs is not None and args.mode is not None:
        parser.error("--pairs is a separate diagnostic mode; do not combine it with --mode")
    if args.policy is not None and args.mode not in (None, "plan", "qualify"):
        parser.error("--policy is only valid for plan or qualify")
    if args.workload is not None and not (args.mode == "smoke" or args.quick):
        parser.error("--workload is only valid for smoke")
    if args.resume is not None and args.mode != "qualify":
        parser.error("--resume is only valid with --mode qualify")
    if args.reuse_from is not None and args.mode not in (None, "plan", "qualify"):
        parser.error("--reuse-from is only valid for plan or qualify")
    if args.authorization is not None and args.mode not in (None, "plan", "qualify"):
        parser.error("--authorization is only valid for plan or qualify")

    if args.pairs is not None:
        mode = "legacy"
    elif args.quick:
        mode = "smoke"
        if args.workload is None:
            args.workload = "short_pass"
        print("--quick is deprecated; running a bounded smoke comparison", file=sys.stderr)
    elif args.mode is not None:
        mode = args.mode
    else:
        mode = "plan"
    if mode == "smoke" and args.workload is None:
        parser.error("--mode smoke requires --workload")

    decision, auth_problems = _load_authorization(args.authorization)
    policy: dict[str, Any] | None = None
    policy_problems: list[str] = []
    if mode in ("plan", "qualify"):
        if args.policy is not None or mode == "qualify":
            policy, policy_problems = _policy_file(args.policy, decision=decision, mode=mode)
        else:
            policy_problems = ["no policy supplied (--policy)"]
        policy_problems = [*auth_problems, *policy_problems]

    if mode == "plan":
        plan = _build_plan(
            policy,
            policy_problems,
            _load_artifact(args.reuse_from),
            args.reuse_from,
            args.policy,
        )
        print(_serialize_report(plan) if args.json else _text_summary(plan))
        return 0

    if mode == "qualify" and policy is None:
        unavailable = {
            "kind": "worker-paired-evidence",
            "schema_version": EVIDENCE_SCHEMA_VERSION,
            "mode": "qualify",
            "evidence_kind": "measured",
            "status": "UNPROVEN",
            "reasons": policy_problems,
            "versions": _versions(),
            "dependencies": _dependency_identity(None),
            "blocks": {},
            "cells": {},
            "alpha_ledger": [],
            "budget": {"declared": None, "used": None},
        }
        print(_serialize_report(unavailable) if args.json else _text_summary(unavailable))
        return 1

    bun = shutil.which("bun")
    if bun is None:
        print("bun is required for the bridge benchmark", file=sys.stderr)
        return 2
    python = sys.executable

    if mode == "legacy":
        report, code = _run_legacy(pairs=args.pairs, only=args.only)
        print(_serialize_report(report) if args.json else _text_summary(report))
        return code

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
        cache: dict[str, bytes | None] = {}

        if mode == "smoke":
            smoke = _collect_smoke(work, ws, python, data, wrapper_log, cache, args.workload)
            print(_serialize_report(smoke) if args.json else _text_summary(smoke))
            return 0

        assert policy is not None
        controls = _environment_control_problems(policy)
        if controls:
            blocked = {
                "kind": "worker-paired-evidence",
                "schema_version": EVIDENCE_SCHEMA_VERSION,
                "mode": "qualify",
                "evidence_kind": "measured",
                "status": "UNPROVEN",
                "reasons": controls,
                "versions": _versions(),
                "dependencies": _dependency_identity(policy),
                "blocks": {},
                "cells": {},
                "alpha_ledger": [],
                "budget": {"declared": policy["cost_caps"], "used": None},
            }
            print(_serialize_report(blocked) if args.json else _text_summary(blocked))
            return 1
        resume = _load_artifact(args.resume)
        if resume is not None and resume.get("decision_id") != _decision_id(policy):
            print("resume evidence belongs to a different decision", file=sys.stderr)
            return 2
        if resume is not None:
            stale = _dependency_problems(resume.get("dependencies"), policy)
            if stale:
                print(
                    "resume evidence is stale: " + "; ".join(stale),
                    file=sys.stderr,
                )
                return 2
        reuse_from = _load_artifact(args.reuse_from)
        observed_reuse_sha256 = (
            _canonical_report_hash(reuse_from) if isinstance(reuse_from, dict) else None
        )
        try:
            collected = _collect_sequential(
                work,
                ws,
                python,
                data,
                wrapper_log,
                cache,
                policy,
                reuse_from,
                resume,
            )
        except ValueError as error:
            print(f"invalid resume evidence: {error}", file=sys.stderr)
            return 2
    evidence: dict[str, Any] = {
        "kind": "worker-paired-evidence",
        "schema_version": EVIDENCE_SCHEMA_VERSION,
        "mode": "qualify",
        "evidence_kind": "measured",
        "decision_id": _decision_id(policy),
        "policy": policy,
        "policy_sha256": policy_digest(policy),
        "versions": _versions(),
        "dependencies": _dependency_identity(policy),
        "input_bytes": {name: len(text.encode()) for name, text in data.items()},
        **collected,
    }
    expected_reuse_sha256 = (
        decision.get("expected_reuse_sha256") if isinstance(decision, dict) else None
    )
    evidence["qualification"] = qualification(
        evidence,
        policy=policy,
        expected_reuse_sha256=expected_reuse_sha256,
        actual_reuse_sha256=observed_reuse_sha256,
    )
    print(_serialize_report(evidence) if args.json else _text_summary(evidence))
    return verdict_exit_code(evidence["qualification"], quick=False)


if __name__ == "__main__":
    raise SystemExit(main())
