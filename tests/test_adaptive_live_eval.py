"""M15: prepared live evaluation for legacy vs adaptive, verified offline."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path
from typing import Any

import pytest

from terse.core.evaluation import UsageEvent

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    import sys

    spec = importlib.util.spec_from_file_location(
        "adaptive_live_eval", REPO / "benchmarks" / "adaptive_live_eval.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EVAL = _load()


def _usage(arm: str, total_input: int = 100, outcome: str = "success") -> UsageEvent:
    return UsageEvent(
        provider="opencode",
        request_id=f"r-{arm}",
        attempt_id=f"a-{arm}",
        input_tokens=total_input,
        output_tokens=20,
        cached_input_tokens=40,
        outcome=outcome,
    )


def _attempt(
    task: str, trial: int, arm: str, correct: bool, total_input: int = 100, outcome: str = "success"
) -> Any:
    return EVAL.Attempt(
        task_id=task,
        trial=trial,
        arm=arm,
        order=0,
        output="x",
        correct=correct,
        usage=_usage(arm, total_input, outcome),
    )


def test_arm_order_alternates_and_keeps_both_arms() -> None:
    first = [EVAL.arm_order(7, "task", trial) for trial in range(4)]
    assert all(set(order) == {"legacy", "adaptive"} for order in first)
    assert first[0] != first[1]
    assert first[0] == first[2]
    assert first == [EVAL.arm_order(7, "task", trial) for trial in range(4)]


def test_arm_options_only_toggle_renderer() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("."))
    legacy = config.arm_options("legacy")
    adaptive = config.arm_options("adaptive")
    assert legacy["transport"] == adaptive["transport"] == "oneshot"
    assert legacy["adaptiveRendering"] is False
    assert adaptive["adaptiveRendering"] is True
    with pytest.raises(ValueError):
        config.arm_options("both")


def test_numeric_oracle_rejects_float_rounding() -> None:
    task = EVAL.Task(task_id="t", prompt="p", numeric_literals=("1e-400", "1.234567890123456789"))
    rounded = '{"rows": [{"n": 0.0}, {"n": 1.2345678901234567}]}'
    exact = '{"rows": [{"n": 1e-400}, {"n": 1.234567890123456789}]}'
    assert EVAL.check_task(task, rounded)[0] is False
    assert EVAL.check_task(task, exact)[0] is True


def test_attribution_oracle_checks_paths_and_symbols() -> None:
    task = EVAL.Task(
        task_id="t", prompt="p", expected_paths=("pkg/a.py",), expected_symbols=("helper",)
    )
    assert EVAL.check_task(task, "pkg/a.py: def helper()")[0] is True
    assert EVAL.check_task(task, "def helper()")[0] is False
    assert EVAL.check_task(task, "pkg/a.py")[0] is False


def test_summary_counts_failures_in_denominator() -> None:
    attempts = [
        _attempt("t", 0, "adaptive", True, 100),
        _attempt("t", 1, "adaptive", False, 50),
        _attempt("t", 2, "adaptive", False, 30, outcome="failure"),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["attempts"] == 3
    assert summary["accepted"] == 1
    assert summary["failed"] == 1
    assert summary["total_tokens"] == 240  # every attempt, kept
    assert summary["tokens_per_accepted"] == 240.0


def test_zero_accepted_is_undefined_never_zero() -> None:
    summary = EVAL.summarize([_attempt("t", 0, "adaptive", False)])
    assert summary["accepted"] == 0
    assert summary["tokens_per_accepted"] is None


def test_paired_analysis_reports_median_ci_and_regressions() -> None:
    attempts = []
    for trial, (legacy_in, adaptive_in) in enumerate(((100, 80), (100, 120), (100, 90))):
        attempts.append(_attempt("t", trial, "legacy", True, legacy_in))
        attempts.append(_attempt("t", trial, "adaptive", True, adaptive_in))
    report = EVAL.paired_analysis(attempts, seed=7)
    assert report["pairs"] == 3
    assert report["median_total_delta"] == -10
    assert report["adaptive_cheaper_pairs"] == 2
    assert report["regressed_pairs"] == 1
    assert report["median_total_delta_ci95"] is not None
    assert report["unmatched_or_missing"] == []


def test_dry_run_is_offline_and_detects_the_legacy_defect() -> None:
    config = EVAL.EvalConfig(model="", workspace=Path("."), trials=2, seed=7)
    report = EVAL.dry_run(config)
    assert report["live"] is False
    assert report["arms"]["legacy"]["accepted"] < report["arms"]["legacy"]["completed"]
    assert report["arms"]["adaptive"]["tokens_per_accepted"] is not None
    assert report["paired"]["pairs"] == 4
    assert "synthetic plumbing only" in report["note"]


def test_live_guard_refuses_without_authorization(capsys: Any) -> None:
    assert EVAL.live_authorized({}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1"}) is False
    assert EVAL.live_authorized({"TERSE_EVAL_MODEL": "m"}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m"}) is True


def test_cli_dry_run_emits_json(capsys: Any) -> None:
    assert EVAL.main(["--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "adaptive-live-eval"
    assert payload["config"]["transport"] == "oneshot"
