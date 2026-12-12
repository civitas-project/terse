"""C05/C06: independent oracles and empirical-evidence integrity.

Independent expectations: authoritative fixtures live outside the model's
writable scope; tampering is an integrity failure; a subprocess is not a
sandbox; schedule, usage and qualification predicates are validated against
the plan and the recorded evidence instead of defaults.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path

from terse.core.evaluation import UsageEvent

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_c05", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def record(
    task_id: str,
    arm: str,
    trial: int = 0,
    *,
    tokens: int | None = 1000,
    correct: bool = True,
    fingerprint: str = "fp",
    usage_complete: bool = True,
    isolated: bool | None = True,
    optimization: bool = True,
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
        arm_config="terse-plugin" if arm == "terse" else "baseline",
        isolated=isolated,
        oracle_intact=True,
        optimization_evidence=(
            ("tool_output_reduction", "verified" if optimization else "failure"),
        )
        if arm == "terse"
        else (),
    )


def full_records(*, native: int = 1000, terse: int = 800) -> list[ev.RunRecord]:
    records: list[ev.RunRecord] = []
    for task in ev.TASKS:
        records.append(record(task.task_id, "native", tokens=native))
        records.append(record(task.task_id, "terse", tokens=terse))
    return records


def planned(records: list[ev.RunRecord]) -> set[tuple[str, int]]:
    return {(r.task_id, r.trial) for r in records}


# -- C05 ---------------------------------------------------------------------


def test_c05_authoritative_oracle_ignores_tampered_writable_tests(tmp_path: Path) -> None:
    task = next(t for t in ev.TASKS if t.task_id == "repair-bug")
    work = tmp_path / "work"
    work.mkdir()
    task.build(work)
    oracle_root = tmp_path / "oracle"
    oracle_root.mkdir()
    ev._snapshot_oracle_fixtures(work, oracle_root, task.mutable)
    # The model rewrites the visible test to always pass.
    (work / "test_calc.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    assert ev._oracle_modified(work, oracle_root) == ["test_calc.py"]
    # The oracle still evaluates the authoritative test against the buggy code.
    assert task.oracle(work, "fixed", oracle_root) is False


def test_c05_allowed_modification_keeps_oracle_identity(tmp_path: Path) -> None:
    task = next(t for t in ev.TASKS if t.task_id == "repair-bug")
    work = tmp_path / "work"
    work.mkdir()
    task.build(work)
    oracle_root = tmp_path / "oracle"
    oracle_root.mkdir()
    ev._snapshot_oracle_fixtures(work, oracle_root, task.mutable)
    task.golden(work)  # calc.py is the only allowed modification
    assert ev._oracle_modified(work, oracle_root) == []
    assert task.oracle(work, "fixed", oracle_root) is True


def test_c05_subprocess_is_never_reported_as_isolation() -> None:
    task = ev.TASKS[0]
    result = ev._record_from_events(
        task,
        "native",
        0,
        events=[],
        tool_calls=0,
        correct=False,
        wall_s=0.0,
        error="",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
    )
    assert result.isolated is None


# -- C06 ---------------------------------------------------------------------


def test_c06_schedule_validated_against_plan_not_arrivals() -> None:
    records = full_records()
    plan = planned(records)
    # Missing one arm: planned schedule is not satisfied.
    missing = records[:-1]
    report = ev.build_report(
        missing, model="m", mode="live", harness_version="v", planned_pairs=plan
    )
    assert report["schedule"]["missing_pairs"] == [[records[-1].task_id, 0]]
    assert report["overall"]["pairs_matched"] is False
    assert "unmatched_pairs" in report["ac14_blockers"]
    # Duplicate record for an existing pair is rejected.
    duplicated = [*records, record(records[0].task_id, "native")]
    report = ev.build_report(
        duplicated, model="m", mode="live", harness_version="v", planned_pairs=plan
    )
    assert report["schedule"]["duplicate_pairs"] == [[records[0].task_id, 0]]
    # Unknown task identifiers are rejected.
    unknown = full_records()
    unknown[0].task_id = "ghost-task"
    report = ev.build_report(
        unknown, model="m", mode="live", harness_version="v", planned_pairs=planned(unknown)
    )
    assert report["schedule"]["unknown_task_ids"] == ["ghost-task"]
    assert report["overall"]["predicates"]["integrity"] == "violated"


def test_c06_incomplete_fingerprint_is_unknown_not_ok() -> None:
    records = full_records()
    records[0].env_fingerprint = ""
    report = ev.build_report(
        records, model="m", mode="live", harness_version="v", planned_pairs=planned(records)
    )
    assert report["overall"]["predicates"]["integrity"] == "unknown"


def test_c06_interrupted_stream_keeps_partial_usage_but_stays_incomplete() -> None:
    task = ev.TASKS[0]
    events = [
        UsageEvent(
            provider="opencode",
            request_id="r1",
            attempt_id="a1",
            input_tokens=10,
            output_tokens=5,
            provenance="measured",
        )
    ]
    result = ev._record_from_events(
        task,
        "terse",
        0,
        events=events,
        tool_calls=1,
        correct=False,
        wall_s=1.0,
        error="timeout",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        interrupted=True,
    )
    assert result.total_tokens == 15  # partial usage preserved
    assert result.usage_complete is False  # never reported as complete
    summary = ev.ArmSummary.from_records([result])
    assert summary.tokens_per_accepted is None
    assert summary.partial_tokens == 15


def test_c06_malformed_numeric_fields_are_not_coerced() -> None:
    for bad in ('"10"', "10.5", "true", "-1"):
        stdout = '{"type":"step_finish","part":{"tokens":{"input":' + bad + ',"output":5}}}'
        events, _calls, _text = ev.parse_opencode_events(stdout, "run-1")
        agg = ev.aggregate_attempts(events)
        assert agg.missing == 1, bad
        assert agg.total_tokens == 0, bad


def test_c06_per_workload_regression_separate_from_aggregate() -> None:
    records = full_records()
    for r in records:
        if r.task_id == "repair-bug" and r.arm == "terse":
            r.correct = False
        if r.task_id == "implement-multi" and r.arm == "native":
            r.correct = False
    report = ev.build_report(
        records, model="m", mode="live", harness_version="v", planned_pairs=planned(records)
    )
    assert report["overall"]["predicates"]["correctness"] == "ok"
    assert report["overall"]["predicates"]["per_workload_correctness"] == "violated"
    assert "per_workload_regression" in report["ac14_blockers"]


def test_c06_positive_point_estimate_needs_uncertainty() -> None:
    mixed = []
    savings = [900, 1100, 900, 1100, 900, 900]
    for task, terse_tokens in zip(ev.TASKS, savings, strict=True):
        mixed.append(record(task.task_id, "native", tokens=1000))
        mixed.append(record(task.task_id, "terse", tokens=terse_tokens))
    ci = ev._paired_saving_ci(mixed, seed=1)
    # One pair per workload stratum cannot estimate within-stratum variance.
    assert ci is None
    report = ev.build_report(
        mixed, model="m", mode="live", harness_version="v", planned_pairs=planned(mixed)
    )
    assert report["overall"]["saving"] > 0
    assert "uncertain_saving" in report["ac14_blockers"]
    assert report["ac14"] == "EXPERIMENTAL"


def test_c06_optimization_exercised_is_evidence_not_default() -> None:
    records = full_records()
    for r in records:
        if r.arm == "terse":
            r.optimization_evidence = (("tool_output_reduction", "failure"),)
    report = ev.build_report(
        records, model="m", mode="live", harness_version="v", planned_pairs=planned(records)
    )
    assert report["overall"]["predicates"]["optimization_exercised"] == "violated"
    assert "optimization_not_exercised" in report["ac14_blockers"]


def test_c06_report_persists_machine_readable_evidence() -> None:
    records = full_records()
    report = ev.build_report(
        records, model="m", mode="live", harness_version="v", planned_pairs=planned(records)
    )
    assert len(report["records"]) == len(records)
    assert report["schedule"]["planned_pairs"] == [list(pair) for pair in sorted(planned(records))]
    assert "paired_bootstrap_ci95" in report["uncertainty"]
    assert "token_semantics" in report
