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
import functools
import hashlib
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


def _runtime_versions() -> dict[str, Any]:
    bun = shutil.which("bun")
    return {
        "python": platform.python_version(),
        "uv": subprocess.run(["uv", "--version"], capture_output=True, text=True).stdout.split()[1]
        if shutil.which("uv")
        else "unavailable",
        "bun": subprocess.run([bun, "--version"], capture_output=True, text=True).stdout.strip()
        if bun
        else "unavailable",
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
MIN_PAIRS = 30
MIN_SUSTAINED_REQUESTS = 200
P95_LIMIT = 1.25
FALLBACK_ALLOWANCE = 0.05
MAX_SUSTAINED_STARTS = 2
MAX_RSS_GROWTH_KB = 30_000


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


def qualification(
    report: dict[str, Any], *, quick: bool = False, expected_digest: str | None = None
) -> dict[str, Any]:
    """Fresh qualification against the trusted context of this checkout.

    Expected values come from the environment, never from the report under
    test. A report from another revision, tree, runtime, platform or oracle is
    rejected. `expected_digest` is only a redundant caller check: it can add a
    reason but can never bypass the trusted context. Exact historical replay
    goes through `replay_qualification` or a registered immutable fixture.
    """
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
) -> dict[str, Any]:
    """Evidence-driven qualification with a separate status per configuration.

    Old reports without request-level proof are incomplete, not promotable.
    """
    insufficient: list[str] = []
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
    if not isinstance(pairs, int) or isinstance(pairs, bool) or pairs < MIN_PAIRS:
        insufficient.append(f"fewer than {MIN_PAIRS} matched pairs: {pairs!r}")

    workloads = report.get("workloads")
    if not isinstance(workloads, dict):
        insufficient.append("missing workloads section")
        workloads = {}
    for name in REQUIRED_WORKLOADS:
        entry = workloads.get(name)
        if not isinstance(entry, dict):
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
        for arm in ("oneshot", "worker"):
            summary = sequential.get(arm)
            if isinstance(summary, dict) and isinstance(pairs, int):
                expected = _expected_requests(name, pairs)
                if summary.get("requests") != expected:
                    insufficient.append(
                        f"{name}/{arm}: {summary.get('requests')!r} requests, expected {expected}"
                    )
        burst = entry.get("burst") or {}
        for arm in ("oneshot", "worker"):
            summary = burst.get(arm)
            if isinstance(summary, dict) and summary.get("requests") != _expected_burst(name):
                insufficient.append(
                    f"{name}/burst/{arm}: {summary.get('requests')!r} requests, "
                    f"expected {_expected_burst(name)}"
                )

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
            transport.append(f"{name}: worker fallback rate increase above {FALLBACK_ALLOWANCE}")
    if improved == 0:
        transport.append("no warm p50 latency improvement")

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
        insufficient + scope_reasons("oneshot:legacy") + scope_reasons("worker:legacy") + transport
    )
    adaptive_oneshot = (
        insufficient
        + scope_reasons("oneshot:adaptive")
        + scope_reasons("oneshot:legacy")
        + renderer
    )
    adaptive_worker = (
        insufficient
        + scope_reasons("worker:adaptive")
        + scope_reasons("worker:legacy")
        + renderer
        + transport
    )
    combined = (
        insufficient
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


def _dedupe(reasons: list[str]) -> list[str]:
    seen: dict[str, None] = {}
    for reason in reasons:
        seen.setdefault(reason, None)
    return list(seen)


def qualification_reasons(report: dict[str, Any], *, quick: bool = False) -> list[str]:
    """Flattened reasons from the versioned qualification report."""
    return qualification(report, quick=quick)["reasons"]


def verdict_exit_code(qualification_report: dict[str, Any], *, quick: bool) -> int:
    """CLI verdict: a data-collection run is 0; a full run must be fully qualified.

    A report that is printed but not qualified can never look like success to a
    caller that only inspects the exit status.
    """
    if quick:
        return 0
    configurations = qualification_report.get("configurations") or {}
    if not configurations:
        return 1
    return 0 if all(entry.get("status") == "qualified" for entry in configurations.values()) else 1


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
        "schema_version": QUALIFICATION_SCHEMA_VERSION,
        "evidence_kind": "measured",
        "note": "offline; no model request; latency measured through the real TS bridge",
        "invocation": "uv run python benchmarks/worker_paired.py"
        + (f" --pairs {pairs}" if not args.quick else " --quick"),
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
            # Bursts: 8 concurrent requests per group.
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

        # Sustained-run leak check: long warm worker run, RSS growth bounded.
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

    # Qualification: promotable defaults only with evidence; never enable here.
    report["qualification"] = qualification(report, quick=args.quick)

    text = _serialize_report(report)
    print(text)
    return verdict_exit_code(report["qualification"], quick=args.quick)


if __name__ == "__main__":
    raise SystemExit(main())
