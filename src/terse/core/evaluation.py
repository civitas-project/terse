"""Usage normalization and evidence-driven constrained evaluation.

No weighted composite score exists here by design: eligibility combines
exactness, usage completeness, and non-regression gates separately.
Hard constraints gate eligibility; secondary metrics are reported, never
allowed to compensate for hard-constraint failure or a token regression.
"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class UsageEvent:
    provider: str
    request_id: str
    attempt_id: str
    input_tokens: int = 0
    output_tokens: int = 0
    cached_input_tokens: int = 0
    reasoning_tokens: int = 0
    other_tokens: int = 0
    total_tokens: int | None = None
    cached_subset_of_input: bool = True
    reasoning_subset_of_output: bool = True
    provenance: str = "measured"  # measured | estimated | unavailable
    outcome: str = "success"  # success | failure | cancelled ...


class InvalidUsage(ValueError):
    """A usage event whose counters are impossible or mutually contradictory."""


def usage_problems(event: UsageEvent) -> tuple[str, ...]:
    """Reasons one event's counters are impossible; empty when consistent.

    A provider total may include categories it did not break out (so a larger
    total is not a conflict), but it can never be smaller than the components
    it summarises. Subset categories can never exceed their superset.
    """
    problems: list[str] = []
    counters = {
        "input_tokens": event.input_tokens,
        "output_tokens": event.output_tokens,
        "cached_input_tokens": event.cached_input_tokens,
        "reasoning_tokens": event.reasoning_tokens,
        "other_tokens": event.other_tokens,
    }
    for name, value in counters.items():
        if not isinstance(value, int) or isinstance(value, bool) or value < 0:
            problems.append(f"{name} must be a non-negative integer, got {value!r}")
    total = event.total_tokens
    if total is not None and (not isinstance(total, int) or isinstance(total, bool) or total < 0):
        problems.append(f"total_tokens must be a non-negative integer, got {total!r}")
    if problems:
        return tuple(problems)
    if event.cached_subset_of_input and event.cached_input_tokens > event.input_tokens:
        problems.append("cached_input_tokens exceeds input_tokens while declared a subset")
    if event.reasoning_subset_of_output and event.reasoning_tokens > event.output_tokens:
        problems.append("reasoning_tokens exceeds output_tokens while declared a subset")
    if total is not None:
        lower = event.input_tokens + event.output_tokens + event.other_tokens
        if not event.cached_subset_of_input:
            lower += event.cached_input_tokens
        if not event.reasoning_subset_of_output:
            lower += event.reasoning_tokens
        if total < lower:
            problems.append(f"total_tokens {total} is below the component sum {lower}")
    return tuple(problems)


def validate_usage(event: UsageEvent) -> UsageEvent:
    """Return the event, or raise InvalidUsage naming every inconsistency."""
    problems = usage_problems(event)
    if problems:
        raise InvalidUsage("; ".join(problems))
    return event


def normalize_event_total(event: UsageEvent) -> int | None:
    """Single-count total for one provider-reported event.

    Subset semantics: cached/reasoning are breakdowns of input/output and are
    not added again. Disjoint semantics: only the non-overlapping categories
    are added. Unavailable usage is missing (None), never zero. Impossible or
    conflicting counters raise InvalidUsage instead of being silently summed.
    """
    validate_usage(event)
    if event.provenance == "unavailable":
        return None
    if event.total_tokens is not None:
        # The provider total is authoritative: it may include categories the
        # provider did not break out, and must never be replaced by a partial
        # component sum. usage_problems already rejected a total below them.
        return event.total_tokens
    if (
        event.input_tokens
        or event.output_tokens
        or event.cached_input_tokens
        or event.reasoning_tokens
        or event.other_tokens
    ):
        total = event.input_tokens + event.output_tokens + event.other_tokens
        if not event.cached_subset_of_input:
            total += event.cached_input_tokens
        if not event.reasoning_subset_of_output:
            total += event.reasoning_tokens
        return total
    return None


@dataclass(frozen=True)
class Aggregation:
    total_tokens: int
    counted: int
    missing: int
    estimated: int
    duplicates_removed: int
    conflicts: int = 0

    @property
    def coverage(self) -> float:
        denom = self.counted + self.missing
        return self.counted / denom if denom else 0.0

    @property
    def full_total(self) -> int | None:
        """The complete cost, only when no attempt's usage is missing."""
        return self.total_tokens if self.missing == 0 else None


def aggregate_attempts(events: list[UsageEvent] | tuple[UsageEvent, ...]) -> Aggregation:
    """Deduplicate streaming snapshots by (provider, request_id, attempt_id).

    Every distinct request counts once, including failed attempts. A measured
    snapshot always wins over an unavailable one (an explicit zero is a
    measurement, not an absence); among measured snapshots the largest
    cumulative total wins. Equal totals with different attribution are
    reported as conflicts instead of being silently merged.
    """
    best: dict[tuple[str, str, str], UsageEvent] = {}
    duplicates = 0
    conflicts = 0
    for event in events:
        key = (event.provider, event.request_id, event.attempt_id)
        previous = best.get(key)
        if previous is None:
            best[key] = event
            continue
        duplicates += 1
        previous_total = normalize_event_total(previous)
        new_total = normalize_event_total(event)
        if (
            previous_total is None
            and new_total is not None
            or new_total is not None
            and (previous_total is None or new_total > previous_total)
        ):
            best[key] = event
        elif (
            previous_total is not None
            and new_total == previous_total
            and (
                previous.input_tokens,
                previous.output_tokens,
                previous.other_tokens,
                previous.cached_input_tokens,
                previous.reasoning_tokens,
            )
            != (
                event.input_tokens,
                event.output_tokens,
                event.other_tokens,
                event.cached_input_tokens,
                event.reasoning_tokens,
            )
        ):
            conflicts += 1
    total = 0
    counted = 0
    missing = 0
    estimated = 0
    for event in best.values():
        value = normalize_event_total(event)
        if value is None:
            missing += 1
            continue
        total += value
        counted += 1
        if event.provenance == "estimated":
            estimated += 1
    return Aggregation(
        total_tokens=total,
        counted=counted,
        missing=missing,
        estimated=estimated,
        duplicates_removed=duplicates,
        conflicts=conflicts,
    )


def tokens_per_accepted(total_tokens: float, accepted_completed: int) -> float | None:
    """T_v; undefined (None) when no accepted tasks — never reported as 0."""
    if accepted_completed <= 0:
        return None
    return total_tokens / accepted_completed


def saving(
    baseline_per_accepted: float | None, candidate_per_accepted: float | None
) -> float | None:
    if baseline_per_accepted is None or candidate_per_accepted is None:
        return None
    if baseline_per_accepted <= 0:
        return None
    return 1.0 - candidate_per_accepted / baseline_per_accepted


def evaluate_eligibility(
    *,
    integrity_ok: bool,
    correctness_ok: bool,
    security_ok: bool,
    demonstrated_saving: float | None,
    coverage_complete: bool,
    secondary_ok: bool,
) -> str:
    """Return `eligible`, `experimental`, or `rejected` from pair checks."""
    if not (integrity_ok and correctness_ok and security_ok):
        return "rejected"
    if demonstrated_saving is None or demonstrated_saving <= 0 or not coverage_complete:
        return "experimental"
    if not secondary_ok:
        return "experimental"
    return "eligible"


@dataclass(frozen=True)
class TokenEstimate:
    value: int
    provenance: str = "estimated"
    kind: str = "bytes/4-estimate"


def estimate_from_bytes(byte_count: int) -> TokenEstimate:
    """Bytes are never actual tokens; the estimate says so."""
    if byte_count < 0:
        raise ValueError("byte_count must be >= 0")
    return TokenEstimate(value=(byte_count + 3) // 4)
