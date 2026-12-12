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


def normalize_event_total(event: UsageEvent) -> int | None:
    """Single-count total for one provider-reported event.

    Subset semantics: cached/reasoning are breakdowns of input/output and are
    not added again. Disjoint semantics: only the non-overlapping categories
    are added. Unavailable usage is missing (None), never zero.
    """
    if event.provenance == "unavailable":
        return None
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
    return event.total_tokens


@dataclass(frozen=True)
class Aggregation:
    total_tokens: int
    counted: int
    missing: int
    estimated: int
    duplicates_removed: int

    @property
    def coverage(self) -> float:
        denom = self.counted + self.missing
        return self.counted / denom if denom else 0.0


def aggregate_attempts(events: list[UsageEvent] | tuple[UsageEvent, ...]) -> Aggregation:
    """Deduplicate streaming snapshots by (provider, request_id), keep largest.

    Every distinct request counts once, including failed attempts.
    """
    best: dict[tuple[str, str, str], UsageEvent] = {}
    duplicates = 0
    for event in events:
        key = (event.provider, event.request_id, event.attempt_id)
        if key in best:
            duplicates += 1
            prev_total = normalize_event_total(best[key]) or 0
            new_total = normalize_event_total(event) or 0
            if new_total > prev_total:
                best[key] = event
        else:
            best[key] = event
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
