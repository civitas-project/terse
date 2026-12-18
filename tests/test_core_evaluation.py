"""Evaluation core: usage normalization without double counting (ARCH §11)."""

import pytest

from terse.core.evaluation import (
    UsageEvent,
    aggregate_attempts,
    estimate_from_bytes,
    evaluate_eligibility,
    normalize_event_total,
    saving,
    tokens_per_accepted,
)


def ev(
    request_id: str = "r1",
    input_tokens: int = 100,
    output_tokens: int = 50,
    cached: int = 40,
    reasoning: int = 10,
    provenance: str = "measured",
    **kw: object,
) -> UsageEvent:
    return UsageEvent(
        provider="testprov",
        request_id=request_id,
        attempt_id="a1",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        provenance=provenance,
        **kw,  # type: ignore[arg-type]
    )


def test_subset_tokens_are_not_added_twice() -> None:
    # cached subset of input, reasoning subset of output -> total = 100 + 50
    assert normalize_event_total(ev()) == 150


def test_disjoint_tokens_are_added() -> None:
    event = ev(cached_subset_of_input=False, reasoning_subset_of_output=False)
    assert normalize_event_total(event) == 100 + 50 + 40 + 10


def test_unavailable_usage_is_missing_never_zero() -> None:
    assert normalize_event_total(ev(provenance="unavailable")) is None
    agg = aggregate_attempts([ev(), ev(request_id="r2", provenance="unavailable")])
    assert agg.missing == 1
    assert agg.counted == 1
    assert agg.total_tokens == 150
    assert agg.coverage == 0.5


def test_streaming_snapshots_deduplicated_by_request() -> None:
    small = ev(input_tokens=10, output_tokens=5, cached=0, reasoning=0)
    big = ev(input_tokens=100, output_tokens=50)
    agg = aggregate_attempts([small, big])
    assert agg.total_tokens == 150
    assert agg.duplicates_removed == 1


def test_failed_attempts_count_toward_total() -> None:
    agg = aggregate_attempts([ev(request_id="r1"), ev(request_id="r2", outcome="failure")])
    assert agg.total_tokens == 300


def test_conflicting_total_below_components_is_rejected() -> None:
    # The provider total cannot be smaller than the components it summarises.
    event = ev(input_tokens=10, output_tokens=0, cached=0, reasoning=0, total_tokens=5)
    with pytest.raises(ValueError):
        normalize_event_total(event)


def test_negative_counters_are_rejected() -> None:
    with pytest.raises(ValueError):
        normalize_event_total(ev(input_tokens=-1))
    with pytest.raises(ValueError):
        normalize_event_total(ev(total_tokens=-5))


def test_subset_violation_is_rejected() -> None:
    # A category declared a subset cannot exceed its superset.
    with pytest.raises(ValueError):
        normalize_event_total(ev(input_tokens=10, cached=40))
    with pytest.raises(ValueError):
        normalize_event_total(ev(output_tokens=5, reasoning=10))


def test_total_only_event_is_counted():
    event = ev(input_tokens=0, output_tokens=0, cached=0, reasoning=0, total_tokens=321)
    assert normalize_event_total(event) == 321
    agg = aggregate_attempts([event])
    assert agg.total_tokens == 321
    assert agg.coverage == 1.0


def test_explicitly_measured_zero_is_known_zero_not_missing() -> None:
    event = ev(input_tokens=0, output_tokens=0, cached=0, reasoning=0, total_tokens=0)
    assert normalize_event_total(event) == 0
    agg = aggregate_attempts([event])
    assert (agg.counted, agg.missing, agg.total_tokens) == (1, 0, 0)


def test_partial_aggregation_has_no_full_total() -> None:
    agg = aggregate_attempts([ev(), ev(request_id="r2", provenance="unavailable")])
    assert agg.total_tokens == 150  # known subtotal only
    assert agg.full_total is None
    assert agg.coverage == 0.5


def test_brief_disjoint_and_subset_totals() -> None:
    base = dict(input_tokens=100, output_tokens=20, cached=40, reasoning=10)
    assert normalize_event_total(ev(**base)) == 120  # both extras already included
    assert (
        normalize_event_total(
            ev(**base, cached_subset_of_input=False, reasoning_subset_of_output=False)
        )
        == 170  # every disjoint category added once
    )


def test_mixed_subset_conventions_aggregate_independently() -> None:
    subset = ev(request_id="r1", output_tokens=20)
    disjoint = ev(
        request_id="r2",
        output_tokens=20,
        cached_subset_of_input=False,
        reasoning_subset_of_output=False,
    )
    agg = aggregate_attempts([subset, disjoint])
    assert agg.total_tokens == 120 + 170
    assert agg.counted == 2
    assert agg.coverage == 1.0


def test_tokens_per_accepted_undefined_without_accepted() -> None:
    assert tokens_per_accepted(300, 0) is None
    assert tokens_per_accepted(300, 3) == 100.0


def test_saving_requires_positive_baseline() -> None:
    assert saving(200.0, 150.0) == 0.25
    assert saving(0.0, 150.0) is None
    assert saving(200.0, None) is None


def test_eligibility_hard_constraints_no_weighted_composite() -> None:
    assert (
        evaluate_eligibility(
            integrity_ok=True,
            correctness_ok=True,
            security_ok=True,
            demonstrated_saving=0.2,
            coverage_complete=True,
            secondary_ok=True,
        )
        == "eligible"
    )
    # hard constraint failure cannot be compensated by savings
    assert (
        evaluate_eligibility(
            integrity_ok=False,
            correctness_ok=True,
            security_ok=True,
            demonstrated_saving=0.9,
            coverage_complete=True,
            secondary_ok=True,
        )
        == "rejected"
    )
    # inconclusive evidence stays experimental, never eligible
    assert (
        evaluate_eligibility(
            integrity_ok=True,
            correctness_ok=True,
            security_ok=True,
            demonstrated_saving=None,
            coverage_complete=False,
            secondary_ok=True,
        )
        == "experimental"
    )
    assert (
        evaluate_eligibility(
            integrity_ok=True,
            correctness_ok=True,
            security_ok=True,
            demonstrated_saving=-0.1,
            coverage_complete=True,
            secondary_ok=True,
        )
        == "experimental"
    )


def test_byte_estimate_is_not_reported_as_measured_tokens() -> None:
    est = estimate_from_bytes(400)
    assert est.provenance == "estimated"
    assert est.kind == "bytes/4-estimate"
    assert est.value == 100
