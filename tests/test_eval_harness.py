"""Phase 5 evaluation harness: dry-run validation, aggregation, live guard."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
eval_paired = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = eval_paired
_spec.loader.exec_module(eval_paired)


def test_task_families_cover_directive_set() -> None:
    families = {t.family for t in eval_paired.TASKS}
    assert families == {
        "repository_exploration",
        "bug_diagnosis_and_repair",
        "multi_file_implementation",
        "test_failure_investigation",
        "long_running_context_recovery",
    }


def test_dry_run_validates_and_aggregates() -> None:
    report = eval_paired.build_report(
        eval_paired._dry_run_records(),
        model="dry-run-synthetic",
        mode="dry-run",
        harness_version="test",
    )
    assert report["overall"]["saving"] == pytest.approx(0.2)
    # B07: synthetic dry-run evidence can never qualify, however clean.
    assert report["overall"]["eligibility"] != "eligible"
    assert report["ac14"] == "EXPERIMENTAL"
    assert "synthetic_data" in report["ac14_blockers"]
    assert report["overall"]["coverage_complete"] is True
    assert "no statistical significance" in report["conclusion"]  # n=1/arm


def test_live_guard_refuses_without_authorization(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TERSE_LIVE_EVAL", raising=False)
    assert eval_paired.main([]) == 2


def test_parse_pilot_shape_events() -> None:
    stdout = "\n".join(
        json.dumps(
            {
                "type": "step_finish",
                "sessionID": "ses_x",
                "part": {
                    "tokens": {
                        "input": 100,
                        "output": 10,
                        "reasoning": 0,
                        "cache": {"read": 0, "write": 0},
                    }
                },
            }
        )
        for _ in range(2)
    )
    events, tool_calls, _text = eval_paired.parse_opencode_events(stdout, "run-1")
    agg = eval_paired.aggregate_attempts(events)
    assert agg.total_tokens == 220
    assert agg.coverage == 1.0
    assert tool_calls == 0


def test_report_missing_usage_is_not_zero_saving() -> None:
    records = [
        eval_paired.RunRecord(
            task_id="repair-bug",
            arm="native",
            trial=0,
            correct=True,
            total_tokens=None,
            coverage_events=0,
            missing_events=1,
            tool_calls=0,
            wall_s=0.1,
        ),
        eval_paired.RunRecord(
            task_id="repair-bug",
            arm="terse",
            trial=0,
            correct=True,
            total_tokens=500,
            coverage_events=1,
            missing_events=0,
            tool_calls=0,
            wall_s=0.1,
        ),
    ]
    report = eval_paired.build_report(records, model="m", mode="live", harness_version="v")
    assert report["overall"]["saving"] is None
    assert report["overall"]["coverage_complete"] is False
    assert report["overall"]["eligibility"] == "experimental"
    assert report["ac14"] == "EXPERIMENTAL"
