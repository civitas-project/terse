"""Lifecycle core: retention and freshness decisions (ARCH §6)."""

from terse.core.lifecycle import Checkpoint, RetentionPolicy, freshness_status, is_expired


def make_checkpoint(created_at: float = 0.0) -> Checkpoint:
    return Checkpoint(
        task_id="t1",
        seq=1,
        objective="fix allocate",
        constraints=("no API change",),
        decisions=(),
        changed_refs=(("src_a", "d" * 64),),
        pending=("run tests",),
        failures=(),
        next_step="run tests",
        created_at=created_at,
    )


def test_retention_defaults_from_blueprint() -> None:
    policy = RetentionPolicy()
    assert policy.checkpoint_days == 30
    assert policy.snapshot_days == 7


def test_checkpoint_expiry() -> None:
    policy = RetentionPolicy()
    cp = make_checkpoint(created_at=0.0)
    assert not is_expired(cp, now=29 * 86400.0, policy=policy)
    assert is_expired(cp, now=31 * 86400.0, policy=policy)


def test_freshness_status_distinguishes_stale_and_unavailable() -> None:
    assert freshness_status("abc", "abc") == "current"
    assert freshness_status("abc", "def") == "stale"
    assert freshness_status("abc", None) == "unavailable"
