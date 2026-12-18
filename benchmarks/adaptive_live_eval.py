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
import json
import random
import statistics
from collections import defaultdict
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from terse.core.evaluation import (
    UsageEvent,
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


@dataclass(frozen=True)
class Task:
    task_id: str
    prompt: str
    numeric_literals: tuple[str, ...] = ()
    expected_paths: tuple[str, ...] = ()
    expected_symbols: tuple[str, ...] = ()


@dataclass(frozen=True)
class Attempt:
    task_id: str
    trial: int
    arm: str
    order: int
    output: str
    correct: bool
    usage: UsageEvent


def arm_order(seed: int, task_id: str, trial: int) -> tuple[str, str]:
    """Alternate the first arm deterministically; every pair has both arms."""
    digest = hashlib.sha256(f"{seed}:{task_id}".encode()).digest()
    first = (digest[0] % 2) ^ (trial % 2)
    return ARMS if first == 0 else ARMS[::-1]


# -- Independent correctness oracles ----------------------------------------


def _tagged_int(literal: str) -> str:
    return f"int:{literal}"


def _tagged_float(literal: str) -> str:
    return f"float:{literal}"


def _tagged_numbers(text: str) -> list[str]:
    """Number lexemes as tagged strings; never a float conversion."""
    decoder = json.JSONDecoder(parse_int=_tagged_int, parse_float=_tagged_float)
    start = min((i for i in (text.find("["), text.find("{")) if i >= 0), default=-1)
    if start < 0:
        return []
    try:
        value, _end = decoder.raw_decode(text[start:])
    except json.JSONDecodeError:
        return []
    found: list[str] = []

    def walk(node: object) -> None:
        if isinstance(node, str) and node.split(":", 1)[0] in ("int", "float"):
            found.append(node.split(":", 1)[1])
        elif isinstance(node, dict):
            for item in node.values():
                walk(item)
        elif isinstance(node, list):
            for item in node:
                walk(item)

    walk(value)
    return found


def check_task(task: Task, output: str) -> tuple[bool, dict[str, bool]]:
    """Independent checks: exact numeric lexemes and symbol/path attribution."""
    seen = _tagged_numbers(output)
    numeric_ok = all(seen.count(literal) >= 1 for literal in task.numeric_literals)
    paths_ok = all(path in output for path in task.expected_paths)
    symbols_ok = all(symbol in output for symbol in task.expected_symbols)
    return numeric_ok and paths_ok and symbols_ok, {
        "numeric": numeric_ok,
        "paths": paths_ok,
        "symbols": symbols_ok,
    }


# -- Accounting -------------------------------------------------------------


def _event_total(event: UsageEvent) -> int | None:
    return normalize_event_total(event)


def summarize(attempts: list[Attempt]) -> dict[str, Any]:
    """Per-arm accounting. Failures stay in the token total and denominator."""
    completed = [a for a in attempts if a.usage.outcome == "success"]
    accepted = [a for a in completed if a.correct]
    totals = [_event_total(a.usage) for a in attempts]
    known = [total for total in totals if total is not None]
    total = sum(known)
    return {
        "attempts": len(attempts),
        "completed": len(completed),
        "failed": len(attempts) - len(completed),
        "accepted": len(accepted),
        "correctness": round(len(accepted) / len(completed), 4) if completed else None,
        "provider_input_tokens": sum(a.usage.input_tokens for a in attempts),
        "cached_input_tokens": sum(a.usage.cached_input_tokens for a in attempts),
        "output_tokens": sum(a.usage.output_tokens for a in attempts),
        "total_tokens": total,
        "missing_usage": len(totals) - len(known),
        # Undefined, never zero, when no task was accepted.
        "tokens_per_accepted": tokens_per_accepted(total, len(accepted)),
    }


def _bootstrap_ci(deltas: list[float], *, seed: int, rounds: int = 2000) -> list[float] | None:
    if len(deltas) < 2:
        return None
    rng = random.Random(seed)
    medians = sorted(statistics.median(rng.choices(deltas, k=len(deltas))) for _ in range(rounds))
    return [round(medians[int(0.025 * rounds)], 3), round(medians[int(0.975 * rounds) - 1], 3)]


def paired_analysis(attempts: list[Attempt], *, seed: int) -> dict[str, Any]:
    """Paired deltas only for pairs where both arms report a usable total."""
    by_pair: dict[tuple[str, int], dict[str, Attempt]] = defaultdict(dict)
    for attempt in attempts:
        by_pair[(attempt.task_id, attempt.trial)][attempt.arm] = attempt
    deltas: list[float] = []
    correctness: list[int] = []
    unmatched: list[str] = []
    for (task_id, trial), arms in sorted(by_pair.items()):
        if set(arms) != set(ARMS):
            unmatched.append(f"{task_id}:{trial}")
            continue
        legacy_total = _event_total(arms["legacy"].usage)
        adaptive_total = _event_total(arms["adaptive"].usage)
        if legacy_total is None or adaptive_total is None:
            unmatched.append(f"{task_id}:{trial}")
            continue
        deltas.append(adaptive_total - legacy_total)
        correctness.append(int(arms["adaptive"].correct) - int(arms["legacy"].correct))
    return {
        "pairs": len(deltas),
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
        "tasks": [
            {
                "task_id": task.task_id,
                "numeric_literals": list(task.numeric_literals),
                "expected_paths": list(task.expected_paths),
                "expected_symbols": list(task.expected_symbols),
            }
            for task in tasks
        ],
    }


# -- Live guard and command contract ----------------------------------------


def live_authorized(env: dict[str, str]) -> bool:
    return env.get("TERSE_LIVE_EVAL") == "1" and bool(env.get("TERSE_EVAL_MODEL"))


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


Completer = Callable[[Task, str, EvalConfig], tuple[str, UsageEvent]]


def run_pairs(
    config: EvalConfig,
    tasks: list[Task],
    completer: Completer,
) -> list[Attempt]:
    """Run every task/trial in alternating arm order with one shared prompt."""
    attempts: list[Attempt] = []
    for task in tasks:
        for trial in range(config.trials):
            for order, arm in enumerate(arm_order(config.seed, task.task_id, trial)):
                output, usage = completer(task, arm, config)
                correct, _checks = check_task(task, output)
                attempts.append(
                    Attempt(
                        task_id=task.task_id,
                        trial=trial,
                        arm=arm,
                        order=order,
                        output=output,
                        correct=correct and usage.outcome == "success",
                        usage=usage,
                    )
                )
    return attempts


# -- Offline fixtures -------------------------------------------------------


def _fixture_tasks() -> list[Task]:
    return [
        Task(
            task_id="numeric",
            prompt="Summarize /ws/pkg/report.py",
            numeric_literals=("1e-400", "1.234567890123456789", "-0"),
            expected_paths=("pkg/report.py",),
            expected_symbols=("render_report",),
        ),
        Task(
            task_id="attribution",
            prompt="Find the symbol in /ws/pkg/reporting.py",
            expected_paths=("pkg/reporting.py",),
            expected_symbols=("render_report",),
        ),
    ]


def _fixture_completer(task: Task, arm: str, config: EvalConfig) -> tuple[str, UsageEvent]:
    """Synthetic plumbing: the legacy arm rounds numbers, the adaptive one does not."""
    if task.task_id == "numeric":
        if arm == "legacy":
            body = (
                "pkg/report.py render_report\n"
                '{"rows": [{"n": 0.0, "line": 0}, {"n": 1.2345678901234567, "line": 1}]}'
            )
        else:
            body = (
                "pkg/report.py render_report\n"
                '{"rows": [{"n": 1e-400, "line": 0}, '
                '{"n": 1.234567890123456789, "line": 1}, {"n": -0, "line": 2}]}'
            )
    else:
        body = "pkg/reporting.py: def render_report(rows): ..."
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
    # Plumbing assertions: the oracles must catch the legacy rounding and the
    # accounting must stay defined only while a task is accepted.
    legacy_numeric = next(a for a in attempts if a.task_id == "numeric" and a.arm == "legacy")
    adaptive_numeric = next(a for a in attempts if a.task_id == "numeric" and a.arm == "adaptive")
    assert legacy_numeric.correct is False
    assert adaptive_numeric.correct is True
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
    parser.add_argument("--trials", type=int, default=2)
    parser.add_argument("--seed", type=int, default=7)
    args = parser.parse_args(argv)
    config = EvalConfig(
        model=args.model,
        workspace=Path(args.workspace),
        trials=args.trials,
        seed=args.seed,
    )
    if args.dry_run:
        report = dry_run(config)
    else:
        import os

        env = dict(os.environ)
        if not live_authorized(env):
            print(
                "refusing live evaluation: set TERSE_LIVE_EVAL=1 and TERSE_EVAL_MODEL "
                "(no model call was made)",
                file=__import__("sys").stderr,
            )
            return 2
        # The sandboxed live runner belongs to benchmarks/eval_paired.py; this
        # prepared harness stops before any provider contact.
        print(
            "live transport is prepared but not executed by this harness; "
            "use benchmarks/eval_paired.py for an authorized live run",
            file=__import__("sys").stderr,
        )
        return 2
    text = json.dumps(report, indent=2, sort_keys=True)
    print(text)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
