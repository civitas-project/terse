"""Checkpoint lifecycle and freshness policies. Pure core."""

from __future__ import annotations

from dataclasses import dataclass

SECONDS_PER_DAY = 86_400.0


@dataclass(frozen=True)
class RetentionPolicy:
    """Blueprint initial defaults; configurable by data class, never implicit
    extension of a source's permitted retention."""

    checkpoint_days: int = 30
    snapshot_days: int = 7
    cache_days: int = 7
    policy_version: int = 1


@dataclass(frozen=True)
class Checkpoint:
    task_id: str
    seq: int
    objective: str
    constraints: tuple[str, ...] = ()
    decisions: tuple[str, ...] = ()
    changed_refs: tuple[tuple[str, str], ...] = ()
    pending: tuple[str, ...] = ()
    failures: tuple[str, ...] = ()
    next_step: str = ""
    created_at: float = 0.0
    superseded_by: int | None = None


def is_expired(checkpoint: Checkpoint, *, now: float, policy: RetentionPolicy) -> bool:
    age = now - checkpoint.created_at
    return age > policy.checkpoint_days * SECONDS_PER_DAY


def freshness_status(expected_digest: str, current_digest: str | None) -> str:
    """current | stale | unavailable — never relabel new bytes as old."""
    if current_digest is None:
        return "unavailable"
    return "current" if current_digest == expected_digest else "stale"
