"""D03: statistical alignment with the primary objective.

Independent expectations: the qualification metric and its bootstrap must
both estimate total attributable tokens (failed attempts included) divided
by accepted completed tasks. Mean per-pair percentage saving stays a
descriptive secondary number and can never create significance.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_d03", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def record(
    task_id: str,
    arm: str,
    trial: int,
    *,
    tokens: int | None,
    correct: bool = True,
    usage_complete: bool = True,
    fingerprint: str = "fp",
) -> ev.RunRecord:
    return ev.RunRecord(
        task_id=task_id,
        arm=arm,
        trial=trial,
        correct=correct,
        total_tokens=tokens,
        coverage_events=1 if tokens is not None else 0,
        missing_events=0 if usage_complete else 1,
        tool_calls=1,
        wall_s=1.0,
        env_fingerprint=fingerprint,
        fixture_hash=task_id,
        usage_complete=usage_complete and tokens is not None,
        token_semantics_verified=True if tokens is not None else None,
        arm_config="terse-plugin" if arm == "terse" else "baseline",
        isolated=None,
        oracle_intact=True,
        optimization_evidence=((("tool_output_reduction", "verified"),) if arm == "terse" else ()),
    )


def paired_costs(
    terse_costs: list[tuple[int, bool]],
) -> list[ev.RunRecord]:
    """5 tasks x (len(terse_costs)) trials, native fixed at 1000 and accepted."""
    records = []
    for task in ev.TASKS[:5]:
        for trial in range(len(terse_costs)):
            records.append(record(task.task_id, "native", trial, tokens=1000))
            tokens, correct = terse_costs[trial]
            records.append(record(task.task_id, "terse", trial, tokens=tokens, correct=correct))
    return records


def test_d03_bootstrap_estimates_tokens_per_accepted_not_mean_pair_saving() -> None:
    # Per pair: +50% then -20% -> positive mean pair saving (15%).
    # Per accepted task, Terse spends 8500 tokens for 5 accepted tasks
    # (1700) versus native 1000: a large regression. The CI must follow the
    # objective, not the flattering secondary mean.
    records = paired_costs([(500, True), (1200, False)])
    ci = ev._paired_saving_ci(records, seed=7)
    assert ev._mean_pair_saving(records) == 0.15
    assert ci is not None and ci[0] <= 0
    report = ev.build_report(
        records,
        model="m",
        mode="live",
        harness_version="v",
        planned_pairs={(r.task_id, r.trial) for r in records},
    )
    assert report["overall"]["saving"] < 0
    assert report["uncertainty"]["mean_per_pair_saving"] == 0.15
    assert "uncertain_saving" in report["ac14_blockers"]


def test_d03_incomplete_usage_makes_uncertainty_unavailable() -> None:
    records = paired_costs([(500, True), (600, True)])
    victim = next(r for r in records if r.arm == "terse")
    victim.usage_complete = False
    assert ev._paired_saving_ci(records, seed=1) is None


def test_d03_zero_accepted_tasks_is_explicit() -> None:
    records = paired_costs([(500, False), (600, False)])
    assert ev._paired_saving_ci(records, seed=1) is None
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert report["overall"]["terse"]["tokens_per_accepted"] is None
    assert report["overall"]["saving"] is None
    assert report["uncertainty"]["paired_bootstrap_ci95"] is None


def test_d03_insufficient_samples_is_not_significant() -> None:
    records = []
    for task in ev.TASKS[:2]:
        records.append(record(task.task_id, "native", 0, tokens=1000))
        records.append(record(task.task_id, "terse", 0, tokens=500))
    assert ev._paired_saving_ci(records, seed=1) is None


def test_d03_single_pair_per_stratum_cannot_estimate_uncertainty() -> None:
    records = []
    for task in ev.TASKS:
        records.append(record(task.task_id, "native", 0, tokens=1000))
        records.append(record(task.task_id, "terse", 0, tokens=800))
    # Every stratum has exactly one pair: stratified resampling has zero
    # variance and would falsely declare the 20% saving significant.
    assert ev._paired_saving_ci(records, seed=1) is None
