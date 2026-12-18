"""M33-M40 accounting contract: authoritative totals and real attempt identity."""

from __future__ import annotations

import importlib.util
import sys
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest

from terse.core.evaluation import (
    InvalidUsage,
    UsageEvent,
    aggregate_attempts,
    normalize_event_total,
)

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "adaptive_live_eval", REPO / "benchmarks" / "adaptive_live_eval.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EVAL = _load()

BASE = UsageEvent(
    provider="p",
    request_id="r",
    attempt_id="1",
    input_tokens=100,
    output_tokens=20,
    cached_input_tokens=40,
    reasoning_tokens=10,
    cached_subset_of_input=False,
    reasoning_subset_of_output=False,
)


def attempt(event: UsageEvent, *, arm: str = "legacy", trial: int = 0, correct: bool = True) -> Any:
    return EVAL.Attempt("task", trial, arm, 0, "", correct, (event,))


def test_provider_total_is_authoritative_and_never_recomputed() -> None:
    assert normalize_event_total(BASE) == 170
    assert normalize_event_total(replace(BASE, total_tokens=200)) == 200
    subset = replace(BASE, cached_subset_of_input=True, reasoning_subset_of_output=True)
    assert normalize_event_total(subset) == 120


def test_provider_total_below_components_is_unusable_evidence() -> None:
    with pytest.raises(InvalidUsage):
        normalize_event_total(replace(BASE, total_tokens=169))
    with pytest.raises(InvalidUsage):
        normalize_event_total(replace(BASE, total_tokens=True))


def test_measured_zero_wins_over_unknown_in_both_orders() -> None:
    unknown = UsageEvent(provider="p", request_id="one", attempt_id="1", provenance="unavailable")
    zero = replace(unknown, total_tokens=0, provenance="measured")
    for events in ([unknown, zero], [zero, unknown]):
        aggregation = aggregate_attempts(events)
        assert aggregation.full_total == 0
        assert aggregation.missing == 0


def test_unknown_without_measurement_stays_unknown() -> None:
    unknown = UsageEvent(provider="p", request_id="one", attempt_id="1", provenance="unavailable")
    aggregation = aggregate_attempts([unknown])
    assert aggregation.full_total is None
    assert aggregation.missing == 1


def test_distinct_requests_and_retries_are_never_merged() -> None:
    one = UsageEvent(provider="p", request_id="r1", attempt_id="1", input_tokens=100)
    retry = replace(one, attempt_id="2")
    other_request = replace(one, request_id="r2")
    assert aggregate_attempts([one, retry]).full_total == 200
    assert aggregate_attempts([one, other_request]).full_total == 200


def test_equal_totals_with_different_attribution_report_a_conflict() -> None:
    first = UsageEvent(provider="p", request_id="r", attempt_id="1", input_tokens=100)
    second = UsageEvent(
        provider="p", request_id="r", attempt_id="1", input_tokens=60, output_tokens=40
    )
    aggregation = aggregate_attempts([first, second])
    assert aggregation.full_total == 100
    assert aggregation.conflicts == 1


def test_paired_duplicate_attempt_is_one_hundred_token_attempt() -> None:
    legacy = attempt(UsageEvent(provider="p", request_id="a", attempt_id="1", input_tokens=100))
    adaptive = attempt(
        UsageEvent(provider="p", request_id="c", attempt_id="1", input_tokens=100), arm="adaptive"
    )
    result = EVAL.paired_analysis([legacy, legacy, adaptive], seed=1)
    assert result["median_total_delta"] == 0
    assert result["pairs"] == 1


def test_paired_retry_with_distinct_attempt_id_is_charged() -> None:
    first = UsageEvent(provider="p", request_id="a", attempt_id="1", input_tokens=100)
    retry = replace(first, attempt_id="2", input_tokens=50)
    adaptive = UsageEvent(provider="p", request_id="b", attempt_id="1", input_tokens=100)
    result = EVAL.paired_analysis(
        [attempt(first), attempt(retry), attempt(adaptive, arm="adaptive")], seed=1
    )
    assert result["median_total_delta"] == -50


def test_paired_distinct_requests_with_identical_numbers_are_not_collapsed() -> None:
    one = UsageEvent(provider="p", request_id="a1", attempt_id="1", input_tokens=100)
    two = replace(one, request_id="a2")
    adaptive = UsageEvent(provider="p", request_id="b", attempt_id="1", input_tokens=100)
    result = EVAL.paired_analysis(
        [attempt(one), attempt(two), attempt(adaptive, arm="adaptive")], seed=1
    )
    assert result["median_total_delta"] == -100


def test_terminal_request_decides_completion() -> None:
    success = UsageEvent(provider="p", request_id="r1", attempt_id="1", outcome="success")
    later_incomplete = replace(success, request_id="r2", outcome="failure")
    cancelled = replace(success, request_id="r3", outcome="cancelled")
    assert EVAL._attempt_completed((success,)) is True
    assert EVAL._attempt_completed((success, later_incomplete)) is False
    assert EVAL._attempt_completed((later_incomplete, success)) is True
    assert EVAL._attempt_completed((success, cancelled)) is False
    assert EVAL._attempt_completed(()) is False


def test_stream_completion_marks_only_a_terminal_success() -> None:
    first = UsageEvent(provider="p", request_id="r1", attempt_id="1", outcome="success")
    second = replace(first, request_id="r2", outcome="success")
    assert EVAL._attempt_completed(EVAL._usage_from_stream([first, second], "run", complete=True))
    assert not EVAL._attempt_completed(
        EVAL._usage_from_stream([first, second], "run", complete=False)
    )


def test_partial_coverage_keeps_cost_undefined_but_correctness_graded() -> None:
    known = attempt(UsageEvent(provider="p", request_id="a", attempt_id="1", input_tokens=100))
    missing = attempt(
        UsageEvent(provider="p", request_id="b", attempt_id="1", provenance="unavailable"),
        trial=1,
    )
    summary = EVAL.summarize([known, missing])
    assert summary["full_total_tokens"] is None
    assert summary["missing_usage"] == 1
    paired = EVAL.paired_analysis(
        [known, replace(missing, trial=0, arm="adaptive", correct=False)], seed=1
    )
    assert paired["correctness_delta"] == -1
