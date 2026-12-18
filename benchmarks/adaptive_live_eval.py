#!/usr/bin/env python3
"""Prepared, opt-in live evaluation: legacy vs adaptive rendering, paired.

No model is ever called by this module's offline path. Live execution needs
both ``TERSE_LIVE_EVAL=1`` and an explicit model, and even then it only runs
through the same OpenCode standalone command contract used by
``benchmarks/eval_paired.py``; the sandboxed live runner stays in that
evaluator. This module owns the part that can be verified offline:

- one fixed transport, provider, model, cache policy, workspace and prompt
  per pair; only the renderer option differs between the two arms;
- alternating arm order across trials;
- independent correctness oracles (exact numeric lexemes, symbol/path
  attribution) that never trust the reduced text itself;
- provider input / cached input / output / total accounting, failures kept
  in the denominator and ``tokens_per_accepted`` undefined at zero accepted;
- paired uncertainty (median paired delta with a seeded bootstrap CI).

Usage:
    uv run python benchmarks/adaptive_live_eval.py --dry-run --json
    TERSE_LIVE_EVAL=1 uv run python benchmarks/adaptive_live_eval.py --model <m>
"""

from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import random
import shutil
import statistics
import subprocess
import sys
import tempfile
import time
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path
from typing import Any

from terse.core.evaluation import (
    UsageEvent,
    aggregate_attempts,
    normalize_event_total,
    tokens_per_accepted,
)

ARMS = ("legacy", "adaptive")


@dataclass(frozen=True)
class EvalConfig:
    """One matched pair context. Transport is fixed; only the arm differs."""

    model: str
    workspace: Path
    trials: int = 1
    seed: int = 7
    transport: str = "oneshot"
    cache_policy: str = "provider-default"
    provider: str = "opencode"

    def arm_options(self, arm: str) -> dict[str, Any]:
        if arm not in ARMS:
            raise ValueError(f"unknown arm {arm!r}")
        return {
            "transport": self.transport,
            "adaptiveRendering": arm == "adaptive",
        }


def bridge_options(config: EvalConfig, arm: str) -> dict[str, Any]:
    """The exact OpenCode bridge options for one arm; only the renderer differs."""
    return {
        "enabled": True,
        "snapshotOriginal": True,
        "timeoutMs": 15_000,
        "pythonCommand": sys.executable,
        **config.arm_options(arm),
    }


# -- Token accounting --------------------------------------------------------


def _local_tokenizer() -> tuple[Callable[[str], int] | None, str | None]:
    """Use only an already-installed tokenizer; never download one.

    No approved tokenizer is bundled with this repository, and both tiktoken
    and transformers may fetch encoding files on first use, which this run
    forbids. Exact counts are therefore unavailable unless a caller injects a
    verified counter.
    """
    return None, None


def token_accounting(
    text: str,
    *,
    counter: Callable[[str], int] | None = None,
    tokenizer: str | None = None,
) -> dict[str, Any]:
    """Separate bytes, the bytes/4 estimate and exact tokenizer counts.

    ``approx_tokens`` is explicitly an estimate; it is never reported as a
    measured token count. Provider usage is accounted elsewhere from
    ``UsageEvent``.
    """
    raw = text.encode("utf-8")
    report: dict[str, Any] = {
        "utf8_bytes": len(raw),
        "approx_tokens": (len(raw) + 3) // 4,
        "approx_method": "bytes/4-estimate",
        "exact_tokens": None,
        "tokenizer": None,
        "exact_provenance": "unavailable",
    }
    if counter is None:
        counter, tokenizer = _local_tokenizer()
    if counter is not None and tokenizer:
        report["exact_tokens"] = counter(text)
        report["tokenizer"] = tokenizer
        report["exact_provenance"] = "measured"
    return report


@dataclass(frozen=True)
class ArmRequest:
    """One dispatched request: everything fixed except the arm's renderer option."""

    task: Task
    trial: int
    arm: str
    order: int
    config: EvalConfig
    options: dict[str, Any]
    prompt: str
    remaining_s: float | None = None
    token_upper_bound: int | None = None


Transport = Callable[[ArmRequest], tuple[str, Any]]


EVALUATOR_VERSION = "2"
RESPONSE_CONTRACT = "rows-v1"
MAX_RESPONSE_CHARS = 2 * 1024 * 1024
MAX_RESPONSE_DEPTH = 64


@dataclass(frozen=True)
class NumberToken:
    """One JSON number literal kept as text, with its grammar category."""

    lexeme: str
    category: str  # "int" | "float"

    def __post_init__(self) -> None:
        if self.category not in ("int", "float"):
            raise ValueError(f"unknown number category {self.category!r}")


@dataclass(frozen=True)
class ExpectedRecord:
    """One required answer row: path and symbol in the same record."""

    path: str
    symbol: str
    line: int | None = None
    numbers: tuple[tuple[str, NumberToken], ...] = ()


@dataclass(frozen=True)
class Task:
    task_id: str
    prompt: str
    records: tuple[ExpectedRecord, ...] = ()
    response_contract: str = RESPONSE_CONTRACT


@dataclass(frozen=True)
class Attempt:
    task_id: str
    trial: int
    arm: str
    order: int
    output: str
    correct: bool
    usage: tuple[UsageEvent, ...]

    def __post_init__(self) -> None:
        # A single event is the one-element case, never a silently merged one.
        if isinstance(self.usage, UsageEvent):
            object.__setattr__(self, "usage", (self.usage,))


class RunStopped(RuntimeError):
    """The run stopped early; the completed attempts are kept as evidence."""

    def __init__(self, reason: str, attempts: list[Attempt]) -> None:
        super().__init__(reason)
        self.reason = reason
        self.attempts = list(attempts)


class BudgetExceeded(RuntimeError):
    """A reservation would over-commit the shared spend budget."""


class Deadline:
    """One monotonic deadline for the whole run, injectable for tests."""

    def __init__(self, seconds: float, clock: Callable[[], float] = time.monotonic) -> None:
        if seconds <= 0:
            raise ValueError("deadline must be positive")
        self._clock = clock
        self._expires_at = clock() + seconds

    def remaining(self) -> float:
        return max(0.0, self._expires_at - self._clock())

    def expired(self) -> bool:
        return self._clock() >= self._expires_at


class BudgetLedger:
    """Shared spend ledger: reserve an upper bound before admitting work.

    Reservations are released on reconciliation. Observed usage is recorded as
    spent; a reservation without usable usage stays *unresolved* and keeps
    counting against the budget without being reported as measured spend.
    """

    def __init__(self, max_total_tokens: int) -> None:
        if max_total_tokens <= 0:
            raise ValueError("max_total_tokens must be positive")
        self.max_total_tokens = max_total_tokens
        self.reserved = 0
        self.unresolved = 0
        self.spent = 0

    def remaining(self) -> int:
        return max(0, self.max_total_tokens - self.spent - self.reserved - self.unresolved)

    def reserve(self, upper_bound: int) -> int:
        if upper_bound <= 0:
            raise ValueError("a reservation must be positive")
        if upper_bound > self.remaining():
            raise BudgetExceeded(
                f"request needs up to {upper_bound} tokens but only "
                f"{self.remaining()} remain in the shared budget"
            )
        self.reserved += upper_bound
        return upper_bound

    def reconcile(self, reservation: int, observed: int | None) -> None:
        if reservation < 0 or reservation > self.reserved:
            raise ValueError("reconciling a reservation that is not outstanding")
        self.reserved -= reservation
        if observed is None:
            self.unresolved += reservation
        else:
            self.spent += observed


def _attempt_events(usage: UsageEvent | tuple[UsageEvent, ...]) -> tuple[UsageEvent, ...]:
    return usage if isinstance(usage, tuple) else (usage,)


def _attempt_completed(events: tuple[UsageEvent, ...]) -> bool:
    """The terminal request decides: an earlier success cannot hide a later
    incomplete, cancelled or failed request in the same attempt."""
    return bool(events) and events[-1].outcome == "success"


def _arm_total(attempts: list[Attempt]) -> int | None:
    # Snapshots of one billed attempt collapse by its real identity first;
    # distinct requests and retries (different attempt IDs) stay separate.
    deduped, _duplicates = _dedupe_usage([event for a in attempts for event in a.usage])
    totals = [normalize_event_total(event) for event in deduped]
    if not totals or any(total is None for total in totals):
        return None
    return sum(total for total in totals if total is not None)


def arm_order(seed: int, task_id: str, trial: int) -> tuple[str, str]:
    """Alternate the first arm deterministically; every pair has both arms."""
    digest = hashlib.sha256(f"{seed}:{task_id}".encode()).digest()
    first = (digest[0] % 2) ^ (trial % 2)
    return ARMS if first == 0 else ARMS[::-1]


# -- Independent correctness oracles ----------------------------------------
#
# The oracle never imports the production minifier or renderer: it re-parses the
# raw model text with a private decoder and compares typed number tokens.


class ResponseError(ValueError):
    """The model output does not satisfy the declared response contract."""


def _number_int(lexeme: str) -> NumberToken:
    return NumberToken(lexeme, "int")


def _number_float(lexeme: str) -> NumberToken:
    return NumberToken(lexeme, "float")


def _reject_constant(name: str) -> None:
    raise ResponseError(f"non-finite constant {name}")


def _no_duplicate_keys(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ResponseError(f"duplicate decoded key {key!r}")
        result[key] = value
    return result


_DECODER = json.JSONDecoder(
    parse_int=_number_int,
    parse_float=_number_float,
    parse_constant=_reject_constant,
    object_pairs_hook=_no_duplicate_keys,
)


def _check_depth(value: object) -> None:
    stack: list[tuple[object, int]] = [(value, 1)]
    while stack:
        node, depth = stack.pop()
        if depth > MAX_RESPONSE_DEPTH:
            raise ResponseError("response nested too deeply")
        if isinstance(node, dict):
            stack.extend((item, depth + 1) for item in node.values())
        elif isinstance(node, list):
            stack.extend((item, depth + 1) for item in node)


def parse_response(text: str) -> dict[str, object]:
    """Validate exactly one complete ``rows-v1`` response.

    The whole output must be one JSON object with exactly one key, ``rows``.
    Fenced or partially valid output is rejected: there is no second guess.
    """
    if len(text) > MAX_RESPONSE_CHARS:
        raise ResponseError("response too large")
    stripped = text.strip()
    if not stripped:
        raise ResponseError("empty response")
    if "```" in stripped:
        raise ResponseError("ambiguous fencing")
    try:
        value, end = _DECODER.raw_decode(stripped)
    except (json.JSONDecodeError, ResponseError, RecursionError) as exc:
        raise ResponseError(f"malformed JSON: {exc}") from exc
    if stripped[end:].strip():
        raise ResponseError("trailing content after the response object")
    _check_depth(value)
    if not isinstance(value, dict) or set(value) != {"rows"}:
        raise ResponseError("response must be an object with exactly one key: rows")
    rows = value["rows"]
    if not isinstance(rows, list):
        raise ResponseError("rows must be a list")
    return value


def _row_matches(
    row: object,
    expected: ExpectedRecord,
    *,
    require_path: bool = True,
    require_symbol: bool = True,
    require_line: bool = True,
    require_numbers: bool = True,
    exact_keys: bool = True,
) -> bool:
    if not isinstance(row, dict):
        return False
    allowed = set()
    if require_path:
        allowed.add("path")
    if require_symbol:
        allowed.add("symbol")
    if require_line and expected.line is not None:
        allowed.add("line")
    if require_numbers:
        allowed.update(field for field, _token in expected.numbers)
    if exact_keys and set(row) != allowed:
        return False
    if require_path and row.get("path") != expected.path:
        return False
    if require_symbol and row.get("symbol") != expected.symbol:
        return False
    if require_line and expected.line is not None:
        line = row.get("line")
        if isinstance(line, NumberToken):
            if line.category != "int" or line.lexeme != str(expected.line):
                return False
        elif isinstance(line, bool) or not isinstance(line, int) or line != expected.line:
            return False
    if require_numbers:
        for field, token in expected.numbers:
            if row.get(field) != token:
                return False
    return True


def _assign(rows: list[object], expected: tuple[ExpectedRecord, ...], **flags: bool) -> bool:
    """One-to-one assignment; duplicates cannot satisfy two expectations."""
    used = [False] * len(rows)

    def place(index: int) -> bool:
        if index == len(expected):
            return True
        for position, row in enumerate(rows):
            if used[position] or not _row_matches(row, expected[index], **flags):
                continue
            used[position] = True
            if place(index + 1):
                return True
            used[position] = False
        return False

    return place(0)


def check_task(task: Task, output: str) -> tuple[bool, dict[str, bool]]:
    """Independent checks against the task's explicit response contract."""
    if task.response_contract != RESPONSE_CONTRACT:
        return False, {"contract": False}
    try:
        response = parse_response(output)
    except ResponseError:
        return False, {"contract": False}
    rows = response["rows"]
    assert isinstance(rows, list)
    expected = task.records
    checks = {
        "contract": True,
        "count": len(expected) > 0 and len(rows) == len(expected),
        "records": _assign(rows, expected),
        "paths": all(
            any(isinstance(row, dict) and row.get("path") == record.path for row in rows)
            for record in expected
        ),
        "symbols": all(
            any(isinstance(row, dict) and row.get("symbol") == record.symbol for row in rows)
            for record in expected
        ),
        "numeric": _assign(
            rows,
            expected,
            require_path=False,
            require_symbol=False,
            require_line=False,
            exact_keys=False,
        ),
    }
    return all(checks.values()), checks


# -- Accounting -------------------------------------------------------------


def _event_total(event: UsageEvent) -> int | None:
    return normalize_event_total(event)


def _dedupe_usage(events: list[UsageEvent]) -> tuple[list[UsageEvent], int]:
    """Every billed attempt exactly once: key (provider, request, attempt).

    A measured snapshot wins over an unavailable one (an explicit zero is a
    measurement); among measured snapshots the largest cumulative total wins.
    """
    best: dict[tuple[str, str, str], UsageEvent] = {}
    duplicates = 0
    for event in events:
        key = (event.provider, event.request_id, event.attempt_id)
        previous = best.get(key)
        if previous is None:
            best[key] = event
            continue
        duplicates += 1
        previous_total = normalize_event_total(previous)
        new_total = normalize_event_total(event)
        if new_total is not None and (previous_total is None or new_total > previous_total):
            best[key] = event
    return list(best.values()), duplicates


def summarize(attempts: list[Attempt]) -> dict[str, Any]:
    """Per-arm accounting. Failures stay in the token total and denominator."""
    completed = [a for a in attempts if _attempt_completed(a.usage)]
    logical: dict[tuple[str, int, str], Attempt] = {}
    for attempt in attempts:
        logical[(attempt.task_id, attempt.trial, attempt.arm)] = attempt  # terminal wins
    accepted = [a for a in logical.values() if _attempt_completed(a.usage) and a.correct]
    events = [event for a in attempts for event in a.usage]
    deduped, duplicates = _dedupe_usage(events)
    totals = [normalize_event_total(event) for event in deduped]
    known = [total for total in totals if total is not None]
    aggregation = aggregate_attempts(events)
    complete = aggregation.missing == 0 and bool(deduped)
    return {
        "attempts": len(attempts),
        "logical_tasks": len(logical),
        "completed": len(completed),
        "failed": len(attempts) - len(completed),
        "accepted": len(accepted),
        "accepted_attempted": round(len(accepted) / len(attempts), 4) if attempts else None,
        "accepted_completed": round(len(accepted) / len(completed), 4) if completed else None,
        "correctness": round(len(accepted) / len(completed), 4) if completed else None,
        "usage_events": len(deduped),
        "duplicate_usage_events_removed": duplicates,
        "usage_conflicts": aggregation.conflicts,
        "usage_coverage": round(aggregation.coverage, 4),
        "provider_input_tokens": sum(event.input_tokens for event in deduped),
        "cached_input_tokens": sum(event.cached_input_tokens for event in deduped),
        "output_tokens": sum(event.output_tokens for event in deduped),
        "reasoning_tokens": sum(event.reasoning_tokens for event in deduped),
        # Missing usage is None, never zero. This is the known subtotal only.
        "total_tokens": sum(known) if known else None,
        # Complete cost, only when every event is accounted for.
        "full_total_tokens": aggregation.full_total,
        "missing_usage": len(totals) - len(known),
        # Undefined unless the whole cost is known and a task was accepted.
        "tokens_per_accepted": (
            tokens_per_accepted(sum(known), len(accepted)) if complete else None
        ),
    }


def _bootstrap_ci(deltas: list[float], *, seed: int, rounds: int = 2000) -> list[float] | None:
    if len(deltas) < 2:
        return None
    rng = random.Random(seed)
    medians = sorted(statistics.median(rng.choices(deltas, k=len(deltas))) for _ in range(rounds))
    return [round(medians[int(0.025 * rounds)], 3), round(medians[int(0.975 * rounds) - 1], 3)]


def paired_analysis(attempts: list[Attempt], *, seed: int) -> dict[str, Any]:
    """Paired deltas; correctness is graded even when a cost is missing.

    Every attempt is kept: retries are never overwritten. The terminal attempt
    per arm decides correctness, and all attempts' usage contributes to cost.
    """
    by_pair: dict[tuple[str, int], dict[str, list[Attempt]]] = defaultdict(
        lambda: defaultdict(list)
    )
    for attempt in attempts:
        by_pair[(attempt.task_id, attempt.trial)][attempt.arm].append(attempt)
    deltas: list[float] = []
    correctness: list[int] = []
    unmatched: list[str] = []
    for (task_id, trial), arms in sorted(by_pair.items()):
        if set(arms) != set(ARMS):
            unmatched.append(f"{task_id}:{trial}")
            continue
        legacy_terminal = arms["legacy"][-1]
        adaptive_terminal = arms["adaptive"][-1]
        correctness.append(int(adaptive_terminal.correct) - int(legacy_terminal.correct))
        legacy_total = _arm_total(arms["legacy"])
        adaptive_total = _arm_total(arms["adaptive"])
        if legacy_total is None or adaptive_total is None:
            unmatched.append(f"{task_id}:{trial}")
            continue
        deltas.append(adaptive_total - legacy_total)
    return {
        "pairs": len(deltas),
        "correctness_pairs": len(correctness),
        "unmatched_or_missing": unmatched,
        "median_total_delta": round(statistics.median(deltas), 3) if deltas else None,
        "median_total_delta_ci95": _bootstrap_ci(deltas, seed=seed),
        "adaptive_cheaper_pairs": sum(1 for d in deltas if d < 0),
        "regressed_pairs": sum(1 for d in deltas if d > 0),
        "correctness_delta": sum(correctness),
    }


def build_report(config: EvalConfig, tasks: list[Task], attempts: list[Attempt]) -> dict[str, Any]:
    return {
        "kind": "adaptive-live-eval",
        "live": False,
        "config": {
            "provider": config.provider,
            "model": config.model,
            "workspace": str(config.workspace),
            "seed": config.seed,
            "trials": config.trials,
            "transport": config.transport,
            "cache_policy": config.cache_policy,
        },
        "arms": {arm: summarize([a for a in attempts if a.arm == arm]) for arm in ARMS},
        "paired": paired_analysis(attempts, seed=config.seed),
        "evaluator": {
            "version": EVALUATOR_VERSION,
            "response_contract": RESPONSE_CONTRACT,
        },
        "tasks": [
            {
                "task_id": task.task_id,
                "response_contract": task.response_contract,
                "records": [
                    {
                        "path": record.path,
                        "symbol": record.symbol,
                        "line": record.line,
                        "numbers": {
                            field: {"lexeme": token.lexeme, "category": token.category}
                            for field, token in record.numbers
                        },
                    }
                    for record in task.records
                ],
            }
            for task in tasks
        ],
    }


# -- Live guard and command contract ----------------------------------------


def live_authorized(env: dict[str, str]) -> bool:
    return env.get("TERSE_LIVE_EVAL") == "1" and bool(env.get("TERSE_EVAL_MODEL"))


def resolve_model(cli_model: str, env: dict[str, str]) -> str:
    """Exactly one nonempty authorised model; CLI and environment cannot conflict."""
    cli = (cli_model or "").strip()
    from_env = (env.get("TERSE_EVAL_MODEL") or "").strip()
    if cli and from_env and cli != from_env:
        raise ValueError(f"conflicting models: --model {cli!r} vs TERSE_EVAL_MODEL {from_env!r}")
    model = cli or from_env
    if not model:
        raise ValueError("no model: pass --model or set TERSE_EVAL_MODEL")
    return model


def live_limits(env: dict[str, str]) -> dict[str, int] | None:
    """Configured spend limits; absent or non-positive values refuse live mode."""
    try:
        tokens = int(env.get("TERSE_EVAL_MAX_TOKENS", ""))
        wall = int(env.get("TERSE_EVAL_MAX_WALL_SECONDS", ""))
    except ValueError:
        return None
    if tokens <= 0 or wall <= 0:
        return None
    return {"max_total_tokens": tokens, "max_wall_seconds": wall}


# Flags that make an agent command enforce a hard per-call token cap. The
# OpenCode standalone contract has none, so its configured maximum is a soft
# threshold: the evaluator can stop queuing work but cannot stop an in-flight
# provider call from consuming more than its reservation.
HARD_CAP_FLAGS = ("--max-tokens",)


def strict_spend_supported(command: list[str]) -> tuple[bool, str]:
    """Whether strict live mode can enforce a hard bound for this command."""
    if any(flag in command for flag in HARD_CAP_FLAGS):
        return True, ""
    return False, (
        "cannot enforce a hard token bound for the opaque agent command: "
        "the configured maximum is a soft threshold, not a spending guarantee"
    )


def live_ready(env: dict[str, str]) -> tuple[bool, str]:
    """Authorization plus configured limits, checked before any subprocess."""
    if not live_authorized(env):
        return False, "set TERSE_LIVE_EVAL=1 and TERSE_EVAL_MODEL (explicit authorization)"
    if live_limits(env) is None:
        return False, "set positive TERSE_EVAL_MAX_TOKENS and TERSE_EVAL_MAX_WALL_SECONDS"
    return True, ""


def opencode_command(model: str, prompt: str) -> list[str]:
    """The existing evaluator's OpenCode standalone contract, unchanged."""
    return [
        "opencode",
        "--standalone",
        "run",
        "--archived",
        "--auto",
        "--format",
        "json",
        "-m",
        model,
        prompt,
    ]


def _eval_paired_module() -> Any:
    path = Path(__file__).resolve().parent / "eval_paired.py"
    spec = importlib.util.spec_from_file_location("adaptive_eval_paired", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def _sandbox_executor(
    command: list[str],
    *,
    workspace: Path,
    home: Path,
    env_extra: dict[str, str] | None = None,
    timeout: float | None = None,
) -> subprocess.CompletedProcess[str]:
    return _eval_paired_module()._run_in_sandbox(
        command,
        workspace=workspace,
        home=home,
        env_extra=env_extra,
        timeout=timeout,
    )


def _prepare_live_workspace(root: Path, request: ArmRequest) -> Path:
    """Copy the workspace, install Terse and write this arm's exact options."""
    evaluator = _eval_paired_module()
    work = Path(tempfile.mkdtemp(prefix=f"terse-adaptive-{request.arm}-"))
    shutil.copytree(
        root,
        work,
        dirs_exist_ok=True,
        ignore=shutil.ignore_patterns(
            ".git", ".venv", "__pycache__", "dist", "node_modules", ".opencode", ".terse"
        ),
    )
    evaluator.install_terse_arm(
        work, adaptive=bool(request.options.get("adaptiveRendering") is True)
    )
    config_path = work / "opencode.json"
    config = json.loads(config_path.read_text(encoding="utf-8"))
    config["plugins"][0]["options"] = request.options
    config_path.write_text(json.dumps(config, indent=2) + "\n", encoding="utf-8")
    return work


def _usage_from_stream(
    events: list[UsageEvent], run_id: str, *, complete: bool
) -> tuple[UsageEvent, ...]:
    """One event per billed attempt, preserving every field the provider sent.

    Snapshots of the same attempt collapse to the largest; nothing is merged
    into an invented aggregate. A missing stream is unavailable, never zero.
    """
    deduped, _duplicates = _dedupe_usage(events)
    outcome = "success" if complete else "failure"
    if not deduped:
        return (
            UsageEvent(
                provider="opencode",
                request_id=run_id,
                attempt_id="1",
                provenance="unavailable",
                outcome=outcome,
            ),
        )
    kept = [
        replace(event, outcome=outcome) if event.outcome in ("", "unknown") else event
        for event in deduped
    ]
    if not complete:
        kept[-1] = replace(kept[-1], outcome="failure")
    return tuple(kept)


def live_transport(
    request: ArmRequest,
    *,
    executor: Callable[..., subprocess.CompletedProcess[str]] | None = None,
    env: dict[str, str] | None = None,
    root: Path | None = None,
) -> tuple[str, tuple[UsageEvent, ...]]:
    """One real arm run through the existing guarded evaluator machinery.

    Refuses before any subprocess or network activity unless the run is
    explicitly authorized and bounded. The executor is injectable so the
    offline test suite can prove the effective per-arm configuration and that
    the run's remaining time reaches the blocking layer.
    """
    environment = dict(os.environ) if env is None else env
    ready, reason = live_ready(environment)
    if not ready:
        raise RuntimeError(f"refusing live evaluation: {reason} (no model call was made)")
    execute = executor or _sandbox_executor
    workspace_root = Path(request.config.workspace) if root is None else root
    workspace = _prepare_live_workspace(workspace_root, request)
    home = Path(tempfile.mkdtemp(prefix="terse-adaptive-home-"))
    run_id = f"{request.task.task_id}-{request.arm}-{request.trial}"
    try:
        proc = execute(
            opencode_command(request.config.model, request.prompt),
            workspace=workspace,
            home=home,
            env_extra={"TERSE_EVAL_RUN_ID": run_id},
            timeout=request.remaining_s,
        )
        parsed = _eval_paired_module().parse_opencode_stream(proc.stdout or "", run_id)
    finally:
        shutil.rmtree(workspace, ignore_errors=True)
        shutil.rmtree(home, ignore_errors=True)
    usage = _usage_from_stream(parsed.events, run_id, complete=parsed.complete)
    return parsed.final_text, usage


def load_tasks(path: Path) -> list[Task]:
    """Load live tasks; the response contract is data, never inferred."""
    raw = json.loads(path.read_text(encoding="utf-8"))
    tasks: list[Task] = []
    for entry in raw:
        records = tuple(
            ExpectedRecord(
                path=record["path"],
                symbol=record["symbol"],
                line=record.get("line"),
                numbers=tuple(
                    (field, NumberToken(token["lexeme"], token["category"]))
                    for field, token in record.get("numbers", {}).items()
                ),
            )
            for record in entry.get("records", [])
        )
        tasks.append(
            Task(
                task_id=entry["task_id"],
                prompt=entry["prompt"],
                records=records,
                response_contract=entry.get("response_contract", RESPONSE_CONTRACT),
            )
        )
    return tasks


def execute_pairs(
    config: EvalConfig,
    tasks: list[Task],
    transport: Transport,
    *,
    deadline: Deadline | None = None,
    budget: BudgetLedger | None = None,
    spend_bound: Callable[[ArmRequest], int | None] | None = None,
) -> list[Attempt]:
    """Run every task/trial in alternating arm order through one transport.

    Each request is fully described before dispatch (fixed prompt, model,
    workspace, seed, cache policy and transport; only the renderer option
    differs), so a spy can prove what each arm actually used. With a deadline
    or budget, dispatch is admitted only while both allow it: a reservation is
    taken before the call and reconciled afterwards, and expiry raises
    RunStopped with the completed evidence instead of starting more work.
    """
    attempts: list[Attempt] = []
    for task in tasks:
        for trial in range(config.trials):
            for order, arm in enumerate(arm_order(config.seed, task.task_id, trial)):
                if deadline is not None and deadline.expired():
                    raise RunStopped("run deadline expired", attempts)
                request = ArmRequest(
                    task=task,
                    trial=trial,
                    arm=arm,
                    order=order,
                    config=config,
                    options=bridge_options(config, arm),
                    prompt=task.prompt,
                    remaining_s=deadline.remaining() if deadline is not None else None,
                )
                reservation = None
                if budget is not None:
                    bound = spend_bound(request) if spend_bound is not None else None
                    if bound is None:
                        raise RunStopped(
                            "no defensible token upper bound for this request; "
                            "refusing strict live mode",
                            attempts,
                        )
                    try:
                        reservation = budget.reserve(bound)
                    except BudgetExceeded as exc:
                        raise RunStopped(str(exc), attempts) from exc
                try:
                    output, usage = transport(request)
                except subprocess.TimeoutExpired as exc:
                    if budget is not None and reservation is not None:
                        budget.reconcile(reservation, None)
                    raise RunStopped("request timed out mid-call", attempts) from exc
                except Exception:
                    if budget is not None and reservation is not None:
                        budget.reconcile(reservation, None)
                    raise
                events = _attempt_events(usage)
                if budget is not None and reservation is not None:
                    totals = [normalize_event_total(event) for event in events]
                    observed = (
                        sum(total for total in totals if total is not None)
                        if totals and all(total is not None for total in totals)
                        else None
                    )
                    budget.reconcile(reservation, observed)
                correct, _checks = check_task(task, output)
                attempts.append(
                    Attempt(
                        task_id=task.task_id,
                        trial=trial,
                        arm=arm,
                        order=order,
                        output=output,
                        correct=correct and _attempt_completed(events),
                        usage=events,
                    )
                )
                if deadline is not None and deadline.expired():
                    raise RunStopped("run deadline expired", attempts)
    return attempts


def run_pairs(
    config: EvalConfig,
    tasks: list[Task],
    completer: Callable[[Task, str, EvalConfig], tuple[str, UsageEvent]],
) -> list[Attempt]:
    """Compatibility wrapper around the shared execution path."""

    def transport(request: ArmRequest) -> tuple[str, UsageEvent]:
        return completer(request.task, request.arm, request.config)

    return execute_pairs(config, tasks, transport)


# -- Offline fixtures -------------------------------------------------------


def _fixture_tasks() -> list[Task]:
    return [
        Task(
            task_id="numeric",
            prompt="Summarize /ws/pkg/report.py: reply with one rows-v1 JSON object.",
            records=(
                ExpectedRecord(
                    path="pkg/report.py",
                    symbol="render_report",
                    line=0,
                    numbers=(("n", NumberToken("1e-400", "float")),),
                ),
            ),
        ),
        Task(
            task_id="attribution",
            prompt="Find render_report in /ws/pkg/reporting.py: reply with one rows-v1 object.",
            records=(ExpectedRecord(path="pkg/reporting.py", symbol="render_report"),),
        ),
    ]


def _fixture_completer(task: Task, arm: str, config: EvalConfig) -> tuple[str, UsageEvent]:
    """Synthetic plumbing only: each arm wins one task, so neither is assumed better."""
    if task.task_id == "numeric":
        value = "0.0" if arm == "legacy" else "1e-400"
        body = (
            '{"rows": [{"path": "pkg/report.py", "symbol": "render_report", '
            f'"line": 0, "n": {value}}}]}}'
        )
    else:
        path = "pkg/reporting.py" if arm == "legacy" else "pkg/other.py"
        body = f'{{"rows": [{{"path": "{path}", "symbol": "render_report"}}]}}'
    usage = UsageEvent(
        provider=config.provider,
        request_id=f"{task.task_id}-{arm}",
        attempt_id=f"{task.task_id}-{arm}-1",
        input_tokens=100 if arm == "legacy" else 80,
        output_tokens=20,
        cached_input_tokens=40,
        cached_subset_of_input=True,
        reasoning_subset_of_output=True,
        outcome="success",
    )
    return body, usage


def dry_run(config: EvalConfig) -> dict[str, Any]:
    attempts = run_pairs(config, _fixture_tasks(), _fixture_completer)
    report = build_report(config, _fixture_tasks(), attempts)
    # Plumbing assertions: the oracles must catch a wrong number and a wrong
    # record, and either synthetic arm may win a task.
    legacy_numeric = next(a for a in attempts if a.task_id == "numeric" and a.arm == "legacy")
    adaptive_numeric = next(a for a in attempts if a.task_id == "numeric" and a.arm == "adaptive")
    legacy_attribution = next(
        a for a in attempts if a.task_id == "attribution" and a.arm == "legacy"
    )
    adaptive_attribution = next(
        a for a in attempts if a.task_id == "attribution" and a.arm == "adaptive"
    )
    assert legacy_numeric.correct is False
    assert adaptive_numeric.correct is True
    assert legacy_attribution.correct is True
    assert adaptive_attribution.correct is False
    assert report["arms"]["adaptive"]["tokens_per_accepted"] is not None
    zero = summarize(
        [
            Attempt(
                task_id="x",
                trial=0,
                arm="adaptive",
                order=0,
                output="wrong",
                correct=False,
                usage=UsageEvent(provider="p", request_id="r", attempt_id="a", input_tokens=5),
            )
        ]
    )
    assert zero["tokens_per_accepted"] is None
    report["note"] = (
        "synthetic plumbing only; provider savings and task quality unverified "
        "until an authorized live run"
    )
    return report


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="offline fixtures; no model calls")
    parser.add_argument("--json", action="store_true")
    parser.add_argument("--model", default="")
    parser.add_argument("--workspace", default=".")
    parser.add_argument("--tasks", default="", help="JSON task manifest for a live run")
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    env = dict(os.environ)
    if args.dry_run:
        config = EvalConfig(
            model=args.model or env.get("TERSE_EVAL_MODEL", ""),
            workspace=Path(args.workspace),
            trials=args.trials,
            seed=args.seed,
        )
        report = dry_run(config)
    else:
        ready, reason = live_ready(env)
        if not ready:
            print(
                f"refusing live evaluation: {reason} (no model call was made)",
                file=sys.stderr,
            )
            return 2
        try:
            model = resolve_model(args.model, env)
        except ValueError as exc:
            print(f"refusing live evaluation: {exc} (no model call was made)", file=sys.stderr)
            return 2
        if not args.tasks:
            print("refusing live evaluation: --tasks manifest required", file=sys.stderr)
            return 2
        supported, why = strict_spend_supported(opencode_command(model, ""))
        if not supported:
            print(
                json.dumps(
                    {
                        "kind": "adaptive-live-eval",
                        "live": False,
                        "readiness": "UNPROVEN",
                        "refused": why,
                        "model": model,
                        "note": "no model call was made",
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2
        limits = live_limits(env)
        assert limits is not None  # live_ready already checked
        config = EvalConfig(
            model=model,
            workspace=Path(args.workspace),
            trials=args.trials,
            seed=args.seed,
        )
        tasks = load_tasks(Path(args.tasks))
        deadline = Deadline(float(limits["max_wall_seconds"]))
        budget = BudgetLedger(limits["max_total_tokens"])
        try:
            attempts = execute_pairs(
                config,
                tasks,
                live_transport,
                deadline=deadline,
                budget=budget,
                spend_bound=lambda request: None,
            )
        except RunStopped as exc:
            report = build_report(config, tasks, exc.attempts)
            report["live"] = False
            report["stopped"] = exc.reason
            report["limits"] = limits
            report["note"] = "incomplete evidence: the run stopped before its scope was covered"
            print(json.dumps(report, indent=2, sort_keys=True))
            return 2
        report = build_report(config, tasks, attempts)
        report["live"] = True
        report["limits"] = limits
        report["note"] = (
            "live paired run through the guarded evaluator; provider usage and task "
            "quality are only as credible as the recorded usage coverage"
        )
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
