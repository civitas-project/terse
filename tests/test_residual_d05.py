"""D05: adaptive admission evaluated correctly.

Independent expectations: a correct bypass is not a failure; a mechanism
that could not run is not the same as one that failed or one that was never
exercised; and effectiveness evidence for one mechanism never generalizes
to the whole architecture.
"""

from __future__ import annotations

import hashlib
import importlib.util
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_d05", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)

from terse.storage import WorkspaceStore  # noqa: E402


def record(
    task_id: str,
    arm: str,
    trial: int = 0,
    *,
    evidence: tuple[tuple[str, str], ...] | None = None,
    tokens: int = 1000,
) -> ev.RunRecord:
    task = next(t for t in ev.TASKS if t.task_id == task_id)
    if evidence is None:
        if arm != "terse":
            evidence = ()
        elif task.expect_bypass:
            evidence = (("tool_output_reduction", "bypass_intentional"),)
        else:
            evidence = tuple(
                (ev._evidence_key(target), "verified") for target in task.optimization_targets
            )
    return ev.RunRecord(
        task_id=task_id,
        arm=arm,
        trial=trial,
        correct=True,
        total_tokens=tokens,
        coverage_events=1,
        missing_events=0,
        tool_calls=1,
        wall_s=1.0,
        env_fingerprint="fp",
        fixture_hash=task_id,
        usage_complete=True,
        token_semantics_verified=True,
        arm_config="terse-plugin" if arm == "terse" else "baseline",
        isolated=None,
        oracle_intact=True,
        optimization_evidence=evidence,
    )


def all_records(trials: int = 2) -> list[ev.RunRecord]:
    records = []
    for task in ev.TASKS:
        for trial in range(trials):
            records.append(record(task.task_id, "native", trial, tokens=1000))
            records.append(record(task.task_id, "terse", trial, tokens=800))
    return records


def predicate(records: list[ev.RunRecord]) -> str:
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    return str(report["overall"]["predicates"]["optimization_exercised"])


def test_d05_intentional_bypass_is_not_a_failure() -> None:
    records = [
        record("explore-components", "native"),
        record("explore-components", "terse"),
    ]
    assert predicate(records) == "unknown"  # not enough workloads, not violated
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert "optimization_not_exercised" not in report["ac14_blockers"]


def test_d05_one_mechanism_cannot_generalize_to_the_architecture() -> None:
    records = all_records()
    assert predicate(records) == "ok"
    # Exercise tool-output reduction everywhere but never context compilation.
    for r in records:
        if r.arm == "terse":
            r.optimization_evidence = tuple(
                (m, s) for m, s in r.optimization_evidence if m != "context_compilation"
            )
    assert predicate(records) == "unknown"


def test_d05_unavailable_is_not_failure() -> None:
    records = all_records()
    for r in records:
        if r.arm == "terse" and r.task_id == "investigate-failure":
            r.optimization_evidence = (("tool_output_reduction", "unavailable"),)
    assert predicate(records) == "unknown"


def test_d05_real_failure_blocks() -> None:
    records = all_records()
    for r in records:
        if r.arm == "terse" and r.task_id == "investigate-failure":
            r.optimization_evidence = (("tool_output_reduction", "failure"),)
    assert predicate(records) == "violated"
    report = ev.build_report(records, model="m", mode="live", harness_version="v")
    assert "optimization_not_exercised" in report["ac14_blockers"]


def test_d05_bypass_evidence_is_classified_from_recorded_decisions(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path)
    store.ensure_schema()
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "tool_output_reduction",
            "action": "pass",
            "format": "pytest",
            "diagnostics": ["small output bypass"],
            "recover_ref": None,
        }
    )
    evidence = ev._optimization_evidence("terse", "", tmp_path, tool_calls=1)
    assert evidence == (("tool_output_reduction", "bypass_intentional"),)


def test_d05_transformation_and_recovery_are_verified(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path)
    store.ensure_schema()
    original = b"original output"
    digest = store.put_blob(
        original,
        ref_id="tool-output",
        relpath="<tool-output>",
        expires_at=ev.time.time() + 3600,
    )
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "tool_output_reduction",
            "action": "transform",
            "format": "pytest",
            "diagnostics": [],
            "recover_ref": f"blob:{digest}",
            "original_sha256": hashlib.sha256(original).hexdigest(),
        }
    )
    evidence = dict(ev._optimization_evidence("terse", "", tmp_path, tool_calls=1))
    assert evidence["tool_output_reduction"] == "verified"
    assert evidence["original_retained"] == "verified"
    assert evidence["recovery_verified_post_run"] == "verified"
    assert evidence["recovery_invoked"] == "unknown"


def test_d05_context_compilation_is_its_own_mechanism(tmp_path: Path) -> None:
    store = WorkspaceStore(tmp_path)
    store.ensure_schema()
    store.record_usage({"kind": "optimization", "mechanism": "context_compilation", "items": 3})
    evidence = dict(ev._optimization_evidence("terse", "", tmp_path, tool_calls=0))
    # Invocation is recorded, but a nonempty bundle alone is not adequate
    # context: delivery (and therefore compilation success) stays unknown
    # without an independent expectation.
    assert evidence["context_compilation"] == "unknown"
    assert evidence["context_delivery"] == "unknown"
