"""B07 false-qualification regression tests for benchmarks/eval_paired.py."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_b07", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def _step(tokens: object, *, part_id: str | None = None, session: str = "ses_x") -> str:
    part: dict[str, object] = {"tokens": tokens}
    if part_id:
        part["id"] = part_id
    return json.dumps({"type": "step_finish", "sessionID": session, "part": part})


def test_b07_missing_token_fields_are_missing_not_zero() -> None:
    stdout = "\n".join(
        [
            _step({"output": 5}, part_id="p1"),  # input missing
            _step({"input": 10}, part_id="p2"),  # output missing
            _step({}, part_id="p3"),
            _step({"input": "x", "output": 1}, part_id="p4"),  # malformed
            _step({"input": 100, "output": 10}, part_id="p5"),
        ]
    )
    events, _calls, _text = ev.parse_opencode_events(stdout, "run-1")
    agg = ev.aggregate_attempts(events)
    assert agg.counted == 1
    assert agg.missing == 4
    assert agg.total_tokens == 110


def test_b07_malformed_usage_is_counted_separately_from_malformed_stream() -> None:
    stdout = _step({"input": "x", "output": 1}, part_id="p1")
    parsed = ev.parse_opencode_stream(stdout + "\n", "run-1")
    assert parsed.malformed_events == 0
    assert parsed.malformed_usage_events == 1
    assert parsed.complete is True


def test_b07_no_tokens_object_is_unavailable() -> None:
    stdout = _step(None, part_id="p1") + "\n" + _step("junk", part_id="p2")
    events, _c, _t = ev.parse_opencode_events(stdout, "run-1")
    agg = ev.aggregate_attempts(events)
    assert agg.counted == 0
    assert agg.missing == 2


def test_b07_cache_and_reasoning_not_double_counted() -> None:
    # OpenCode reports exclusive components: input excludes cache, output
    # excludes reasoning. Every component is counted exactly once.
    stdout = _step(
        {
            "input": 1000,
            "output": 100,
            "reasoning": 40,
            "cache": {"read": 300, "write": 50},
        },
        part_id="p1",
    )
    events, _c, _t = ev.parse_opencode_events(stdout, "run-1")
    agg = ev.aggregate_attempts(events)
    assert agg.total_tokens == 1490
    assert agg.coverage == 1.0


def test_b07_component_totals_cover_cache_reasoning_and_context_sized() -> None:
    cases = [
        # cache-heavy: input is non-cached, so cache.read is added once
        ({"input": 100, "output": 10, "cache": {"read": 9000, "write": 0}}, 9110),
        # reasoning-heavy: output is visible output, reasoning is separate
        ({"input": 100, "output": 10, "reasoning": 900}, 1010),
        # nonzero cache write is preserved instead of being dropped
        ({"input": 100, "output": 10, "cache": {"read": 0, "write": 500}}, 610),
        # context-sized prompt from the pinned upstream example: the
        # components sum correctly even when they describe context occupancy
        (
            {
                "input": 200000,
                "output": 1000,
                "reasoning": 0,
                "cache": {"read": 50000, "write": 0},
            },
            251000,
        ),
    ]
    for index, (tokens, expected) in enumerate(cases):
        stdout = _step(tokens, part_id=f"case-{index}")
        events, _c, _t = ev.parse_opencode_events(stdout, "run-1")
        assert ev.aggregate_attempts(events).total_tokens == expected


def test_b07_duplicate_provider_events_deduplicated() -> None:
    line = _step(
        {"input": 100, "output": 10, "cache": {"read": 50, "write": 5}},
        part_id="dup",
    )
    stdout = "\n".join([line, line, line])
    events, _c, _t = ev.parse_opencode_events(stdout, "run-1")
    agg = ev.aggregate_attempts(events)
    assert agg.counted == 1
    assert agg.total_tokens == 165
    assert agg.duplicates_removed == 2
    breakdown = ev._usage_breakdown(events)
    assert breakdown["cache_read"] == 50
    assert breakdown["cache_write"] == 5
    assert breakdown["events"] == 1
    assert breakdown["duplicates_removed"] == 2


def test_b07_record_persists_sanitized_breakdown_and_semantics_detail() -> None:
    event = ev.UsageEvent(
        provider="opencode",
        request_id="r1",
        attempt_id="run",
        input_tokens=10,
        output_tokens=5,
        cached_input_tokens=4,
        reasoning_tokens=2,
        other_tokens=3,
        total_tokens=24,
        cached_subset_of_input=False,
        reasoning_subset_of_output=False,
    )
    result = ev._record_from_events(
        ev.TASKS[0],
        "native",
        0,
        events=[event],
        tool_calls=1,
        correct=True,
        wall_s=1.0,
        error="",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        token_semantics_verified=False,
        token_semantics_detail="reported total mismatch",
    )
    assert result.usage_breakdown == {
        "input": 10,
        "output": 5,
        "cache_read": 4,
        "cache_write": 3,
        "reasoning": 2,
        "total": 24,
        "unattributed": 0,
        "events": 1,
        "counted_events": 1,
        "unavailable_events": 0,
        "duplicates_removed": 0,
    }
    assert result.token_semantics_detail == "reported total mismatch"
    assert result.usage_diagnosis == "contradicted_semantics"
    assert result.context_sizing == "unknown"


def _record(
    task_id: str,
    arm: str,
    trial: int,
    *,
    tokens: int | None = 1000,
    correct: bool = True,
    fingerprint: str = "fp",
    fixture: str = "fx",
    **kw: object,
) -> ev.RunRecord:
    task = next((t for t in ev.TASKS if t.task_id == task_id), None)
    if arm != "terse" or task is None:
        optimization_evidence: tuple[tuple[str, str], ...] = ()
    elif task.expect_bypass:
        optimization_evidence = (("tool_output_reduction", "bypass_intentional"),)
    else:
        optimization_evidence = tuple(
            (ev._evidence_key(target), "verified") for target in task.optimization_targets
        )
    return ev.RunRecord(
        task_id=task_id,
        arm=arm,
        trial=trial,
        correct=correct,
        total_tokens=tokens,
        coverage_events=1 if tokens is not None else 0,
        missing_events=0 if tokens is not None else 1,
        tool_calls=1,
        wall_s=1.0,
        env_fingerprint=fingerprint,
        fixture_hash=fixture,
        usage_complete=tokens is not None,
        token_semantics_verified=True if tokens is not None else None,
        arm_config="terse-plugin" if arm == "terse" else "baseline",
        arm_config_verified=True,
        isolated=True,
        oracle_intact=True,
        optimization_evidence=optimization_evidence,
        **kw,  # type: ignore[arg-type]
    )


def _complete_records(trials: int, *, native_tokens: int = 1000, terse_tokens: int = 800):
    records = []
    for task in ev.TASKS:
        for trial in range(trials):
            records.append(
                _record(task.task_id, "native", trial, tokens=native_tokens, fixture=task.task_id)
            )
            records.append(
                _record(task.task_id, "terse", trial, tokens=terse_tokens, fixture=task.task_id)
            )
    return records


def test_b07_pilot_point_estimate_alone_cannot_qualify() -> None:
    report = ev.build_report(_complete_records(1), model="m", mode="live", harness_version="v")
    assert report["overall"]["saving"] > 0
    assert report["ac14"] == "EXPERIMENTAL"
    assert "pilot_scale_sample" in report["ac14_blockers"]


def test_b07_complete_multitrial_evidence_can_qualify() -> None:
    records = _complete_records(3)
    report = ev.build_report(
        records,
        model="m",
        mode="live",
        harness_version="v",
        planned_pairs={(r.task_id, r.trial) for r in records},
    )
    assert report["overall"]["predicates"] == {
        "integrity": "ok",
        "correctness": "ok",
        "per_workload_correctness": "ok",
        "security": "ok",
        "secondary": "ok",
        "optimization_exercised": "ok",
        "token_semantics": "ok",
        "configuration_equivalent": "ok",
        "uncertainty": "ok",
    }
    assert report["ac14_blockers"] == []
    assert report["ac14"] == "DEMONSTRATED"


def test_b07_env_mismatch_blocks_qualification() -> None:
    records = _complete_records(3)
    records[0].env_fingerprint = "different-env"
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert report["overall"]["predicates"]["integrity"] == "violated"
    assert report["ac14"] == "EXPERIMENTAL"
    assert "missing_hard_constraint_evidence" in report["ac14_blockers"]


def test_b07_unmatched_pairs_block_qualification() -> None:
    records = _complete_records(3)[:5]  # last pair incomplete
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert "unmatched_pairs" in report["ac14_blockers"]
    assert report["ac14"] == "EXPERIMENTAL"


def test_b07_incomplete_usage_blocks_and_is_not_zero() -> None:
    records = _complete_records(3)
    victim = next(r for r in records if r.arm == "terse")
    victim.total_tokens = None
    victim.usage_complete = False
    victim.coverage_events = 0
    victim.missing_events = 1
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert "incomplete_usage" in report["ac14_blockers"]
    assert report["overall"]["coverage_complete"] is False
    assert report["ac14"] == "EXPERIMENTAL"


def test_b07_correctness_regression_blocks() -> None:
    records = _complete_records(3)
    for r in records:
        if r.arm == "terse":
            r.correct = False
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert "correctness_regression" in report["ac14_blockers"]
    assert report["overall"]["predicates"]["correctness"] == "violated"


def test_b07_unknown_isolation_is_not_security_ok() -> None:
    records = _complete_records(3)
    for r in records:
        r.isolated = None
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert report["overall"]["predicates"]["security"] == "unknown"
    assert report["ac14"] == "EXPERIMENTAL"
    assert report["overall"]["eligibility"] != "eligible"


def test_b07_arm_order_seeded_and_balanced() -> None:
    orders = {ev._arm_order(7, "t", trial) for trial in range(40)}
    assert orders == {("native", "terse"), ("terse", "native")}
    assert ev._arm_order(7, "t", 3) == ev._arm_order(7, "t", 3)


def test_b07_no_inprocess_exec_of_generated_code() -> None:
    source = (REPO / "benchmarks" / "eval_paired.py").read_text()
    assert "exec(" not in source
    assert "_run_pytest_oracle" in source


def test_b07_oracles_are_independent_subprocess_checks(tmp_path: Path) -> None:
    repair = next(t for t in ev.TASKS if t.task_id == "repair-bug")
    work = tmp_path / "repair"
    work.mkdir()
    repair.build(work)
    assert repair.oracle(work, "fixed", None) is False  # buggy fixture fails its tests
    repair.golden(work)
    assert repair.oracle(work, "fixed", None) is True

    impl = next(t for t in ev.TASKS if t.task_id == "implement-multi")
    work2 = tmp_path / "impl"
    work2.mkdir()
    impl.build(work2)
    assert impl.oracle(work2, "done", None) is False
    impl.golden(work2)
    assert impl.oracle(work2, "done", None) is True


def test_b07_all_tasks_representative() -> None:
    assert all(t.representative for t in ev.TASKS)
    assert len(ev.TASKS) == 6
