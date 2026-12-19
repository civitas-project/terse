"""M20: qualification enforces request-level evidence, not aggregates alone."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import math
import os
import platform
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
TREE_SCOPE = ("src", "benchmarks", "bridges", "tests", "pyproject.toml", "uv.lock")


def _load_benchmark() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_gate", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load_benchmark()


def _summary(
    *,
    requests: int = 5,
    transformed: int | None = None,
    p50: float = 10.0,
    p95: float = 20.0,
    fallback: float = 0.0,
    **overrides: Any,
) -> dict[str, Any]:
    transformed = requests if transformed is None else transformed
    base: dict[str, Any] = {
        "requests": requests,
        "unique_keys": requests,
        "p50_ms": p50,
        "p95_ms": p95,
        "fallback_rate": fallback,
        "transformed": transformed,
        "recovery_checked": transformed,
        "recovery_verified": transformed,
        "recovery_failed": [],
        "visible_meaning_failed": [],
        "visible_meaning_unproven": [],
        "unexpected_fallbacks": [],
        "unexpected_transforms": [],
        "missing_originals": [],
        "duplicate_keys": [],
        "outcomes": {"success": requests, "error": 0},
        "transforms_expected": transformed,
        "transforms_verified": transformed,
        "probes": 0,
        "probes_ok": 0,
    }
    base.update(overrides)
    return base


def _report() -> dict[str, Any]:
    pairs = 30
    workloads: dict[str, Any] = {}
    for name in BENCH.REQUIRED_WORKLOADS:
        per_run = ({"near_limit": 3, "large_unicode": 10}.get(name, 20) - 1) * pairs
        burst = 7 if name == "near_limit" else 32
        workloads[name] = {
            "sequential": {
                "oneshot": _summary(requests=per_run, p50=12.0, p95=20.0),
                "worker": _summary(requests=per_run, p50=10.0, p95=20.0),
            },
            "burst": {
                "oneshot": _summary(requests=burst),
                "worker": _summary(requests=burst),
            },
        }
    renderer_paired = {
        name: {
            "legacy": {
                "exact_recovery": True,
                "visible_meaning_ok": True,
                "model_visible_bytes": 100,
                "action": "pass",
            },
            "adaptive": {
                "exact_recovery": True,
                "visible_meaning_ok": True,
                "model_visible_bytes": 90,
                "action": "pass",
            },
            "regression": False,
        }
        for name in BENCH.REQUIRED_RENDERER_WORKLOADS
    }
    renderer_matrix = {
        name: {arm: _summary() for arm in BENCH.REQUIRED_RENDERER_ARMS}
        for name in BENCH.REQUIRED_RENDERER_WORKLOADS
    }
    mixed = {
        scenario: _summary(
            requests=5,
            probes=1,
            probes_ok=1,
            oversized_unchanged=True,
            worker_restarts=0,
        )
        for scenario in BENCH.REQUIRED_MIXED_SCENARIOS
    }
    sustained = _summary(requests=200, p50=16.0, p95=25.0)
    sustained.update({"process_starts": 1, "rss_growth_kb": 100, "peak_rss_kb": 50_000})
    return {
        "kind": "worker-paired-evidence",
        "schema_version": BENCH.EVIDENCE_SCHEMA_VERSION,
        "mode": "qualify",
        "evidence_kind": "measured",
        # Descriptive only: a pair count is never a qualification criterion.
        "pairs": pairs,
        "blocks": {},
        "cells": {},
        "alpha_ledger": [],
        "budget": {
            "declared": {},
            "used": {"blocks": 0, "requests": 0, "process_starts": 0, "wall_seconds": 0.0},
        },
        "dependencies": BENCH._dependency_identity(None),
        "workloads": workloads,
        "renderer_paired": renderer_paired,
        "renderer_matrix": renderer_matrix,
        "mixed_burst": mixed,
        "sustained_run": sustained,
        "context_tables": {
            "all_refs_visible": True,
            "all_bodies_visible": True,
            "bodies_associated": True,
            "legacy_bytes": 1000,
            "adaptive_bytes": 900,
        },
        "hook_runs": {
            "execute.after": _summary(requests=5),
            "tool.execute.after": _summary(requests=5),
        },
        "input_bytes": {name: 1000 for name in BENCH.REQUIRED_WORKLOADS},
        # Independently established context, not values copied from the code
        # under test: the report is fresh only for this checkout and runtime.
        "versions": _independent_versions(),
    }


def _git_bytes(*args: str) -> bytes:
    return subprocess.run(["git", *args], cwd=REPO, capture_output=True, check=True).stdout


def _independent_digest() -> str:
    diff = _git_bytes("diff", "HEAD", "--", *TREE_SCOPE)
    status = _git_bytes("status", "--porcelain", "-uall", "-z", "--", *TREE_SCOPE)
    h = hashlib.sha256(diff + status)
    for entry in status.split(b"\0"):
        if len(entry) <= 3 or entry[:2] != b"??":
            continue
        rel = os.fsdecode(entry[3:])
        path = REPO / rel
        h.update(b"untracked\0")
        h.update(rel.encode())
        h.update(b"\0")
        if path.is_symlink():
            h.update(b"symlink\0")
            h.update(os.fsencode(os.readlink(path)))
        elif path.is_file():
            h.update(path.read_bytes())
        else:
            h.update(b"non-file\0")
        h.update(b"\0")
    return h.hexdigest()


def _independent_versions() -> dict[str, Any]:
    bun = shutil.which("bun")
    return {
        "terse_head": _git_bytes("rev-parse", "HEAD").decode().strip(),
        "diff_digest": _independent_digest(),
        "python": platform.python_version(),
        "uv": subprocess.run(["uv", "--version"], capture_output=True, text=True).stdout.split()[1]
        if shutil.which("uv")
        else "unavailable",
        "bun": subprocess.run([bun, "--version"], capture_output=True, text=True).stdout.strip()
        if bun
        else "unavailable",
        "host": f"{platform.system()}-{platform.machine()}",
        "cpu": platform.processor() or platform.machine(),
        "seed": BENCH.SEED,
        "oracle": "worker-paired-oracle-v2",
    }


def _qualification(report: dict[str, Any]) -> dict[str, Any]:
    return BENCH.qualification(report)


def _reasons(report: dict[str, Any]) -> list[str]:
    return _qualification(report)["reasons"]


def _all_status(report: dict[str, Any]) -> dict[str, str]:
    return {
        name: entry["status"] for name, entry in _qualification(report)["configurations"].items()
    }


def test_clean_measured_report_qualifies_every_configuration() -> None:
    assert _all_status(_report()) == {
        "worker_legacy": "qualified",
        "adaptive_oneshot": "qualified",
        "adaptive_worker": "qualified",
        "combined": "qualified",
    }
    assert _reasons(_report()) == []


def test_old_report_without_request_evidence_is_incomplete() -> None:
    report = _report()
    del report["schema_version"]
    status = _all_status(report)
    assert set(status.values()) == {"insufficient evidence"}
    assert any("cannot be promoted retroactively" in r for r in _reasons(report))


def test_synthetic_only_evidence_is_incomplete() -> None:
    report = _report()
    report["evidence_kind"] = "synthetic"
    assert any("synthetic-only" in r for r in _reasons(report))


def test_quick_run_never_qualifies() -> None:
    assert any("quick run" in r for r in BENCH.qualification_reasons(_report(), quick=True))


def test_missing_required_workload_is_incomplete() -> None:
    report = _report()
    del report["workloads"]["near_limit"]
    assert any("missing required workload near_limit" in r for r in _reasons(report))


def test_malformed_metric_is_incomplete() -> None:
    report = _report()
    report["workloads"]["nested_data"]["sequential"]["worker"]["p50_ms"] = math.nan
    assert any("malformed p50_ms" in r for r in _reasons(report))


def test_duplicate_request_ids_block() -> None:
    report = _report()
    report["workloads"]["nested_data"]["sequential"]["worker"]["unique_keys"] = 599
    assert any("duplicate or absent request IDs" in r for r in _reasons(report))


def test_recovery_mismatch_blocks() -> None:
    report = _report()
    report["workloads"]["nested_data"]["sequential"]["worker"]["recovery_failed"] = ["x:#0"]
    assert any("recovery mismatch" in r for r in _reasons(report))


def test_changed_visible_meaning_blocks() -> None:
    report = _report()
    report["workloads"]["nested_data"]["sequential"]["worker"]["visible_meaning_failed"] = [
        "x:#0:mismatch"
    ]
    assert any("changed visible meaning" in r for r in _reasons(report))


def test_four_of_five_eligible_burst_calls_block() -> None:
    report = _report()
    burst = report["workloads"]["verbose_test_failure"]["burst"]["worker"]
    burst["transformed"] = 4
    burst["recovery_checked"] = 4
    burst["recovery_verified"] = 4
    burst["transforms_expected"] = 5
    burst["transforms_verified"] = 4
    assert any("expected transform did not succeed" in r for r in _reasons(report))


def test_p95_boundary_is_inclusive_then_blocks() -> None:
    at_limit = _report()
    at_limit["workloads"]["nested_data"]["sequential"]["worker"]["p95_ms"] = 25.0
    assert _reasons(at_limit) == []
    over_limit = copy.deepcopy(at_limit)
    over_limit["workloads"]["nested_data"]["sequential"]["worker"]["p95_ms"] = 25.0001
    # A point summary is descriptive: only the sequential interval decides.
    assert _reasons(over_limit) == []
    assert BENCH._verdict("p95_ratio", 1.0, 1.25)["status"] == "PASS"
    assert BENCH._verdict("p95_ratio", 1.2501, 1.4)["status"] == "FAIL"
    assert BENCH._verdict("p95_ratio", 1.0, 1.2501)["status"] == "UNPROVEN"


def test_fallback_boundary_is_inclusive_then_blocks() -> None:
    at_limit = _report()
    at_limit["workloads"]["nested_data"]["sequential"]["oneshot"]["fallback_rate"] = 0.1
    at_limit["workloads"]["nested_data"]["sequential"]["worker"]["fallback_rate"] = 0.15
    assert _reasons(at_limit) == []
    over_limit = copy.deepcopy(at_limit)
    over_limit["workloads"]["nested_data"]["sequential"]["worker"]["fallback_rate"] = 0.1501
    assert _reasons(over_limit) == []
    assert BENCH._verdict("fallback_delta", 0.0, 0.05)["status"] == "PASS"
    assert BENCH._verdict("fallback_delta", 0.0501, 0.2)["status"] == "FAIL"
    assert BENCH._verdict("fallback_delta", 0.0, 0.0501)["status"] == "UNPROVEN"


def test_sustained_run_boundaries() -> None:
    at_limit = _report()
    at_limit["sustained_run"].update({"process_starts": 2, "rss_growth_kb": 30_000})
    assert _reasons(at_limit) == []
    over_limit = copy.deepcopy(at_limit)
    over_limit["sustained_run"].update({"process_starts": 3, "rss_growth_kb": 30_001})
    reasons = _reasons(over_limit)
    assert any("process starts" in r for r in reasons)
    assert any("RSS grew" in r for r in reasons)


def test_point_summaries_cannot_authorize_performance() -> None:
    report = _report()
    for entry in report["workloads"].values():
        entry["sequential"]["worker"]["p50_ms"] = entry["sequential"]["oneshot"]["p50_ms"]
    result = _qualification(report)
    assert result["reasons"] == []
    assert result["performance"]["status"] == "UNPROVEN"
    assert any("policy not supplied" in reason for reason in result["performance"]["reasons"])


def test_renderer_exact_recovery_failure_blocks() -> None:
    report = _report()
    report["renderer_paired"]["nested_data"]["adaptive"]["exact_recovery"] = False
    assert any("exact recovery failed" in r for r in _reasons(report))


def test_renderer_growth_blocks_and_flags_regression() -> None:
    report = _report()
    report["renderer_paired"]["nested_data"]["adaptive"]["model_visible_bytes"] = 120
    report["renderer_paired"]["nested_data"]["regression"] = True
    reasons = _reasons(report)
    assert any("adaptive grew model-visible bytes" in r for r in reasons)
    assert any("regression flag is not false" in r for r in reasons)


def test_renderer_regression_does_not_disqualify_proven_legacy_path() -> None:
    report = _report()
    report["renderer_paired"]["nested_data"]["adaptive"]["exact_recovery"] = False
    status = _all_status(report)
    assert status["worker_legacy"] == "qualified"
    assert status["adaptive_oneshot"] == "unqualified"
    assert status["combined"] == "unqualified"


def test_adaptive_matrix_losing_results_blocks() -> None:
    report = _report()
    report["renderer_matrix"]["precision_json"]["worker:adaptive"]["transformed"] = 0
    report["renderer_matrix"]["precision_json"]["worker:adaptive"]["transforms_expected"] = 5
    report["renderer_matrix"]["precision_json"]["worker:adaptive"]["transforms_verified"] = 0
    reasons = _reasons(report)
    assert any("lost every eligible result" in r for r in reasons)


def test_context_tables_missing_bodies_or_refs_block() -> None:
    report = _report()
    report["context_tables"]["all_bodies_visible"] = False
    assert any("bodies missing" in r for r in _reasons(report))
    report = _report()
    report["context_tables"]["all_refs_visible"] = False
    assert any("references missing" in r for r in _reasons(report))


def test_mixed_burst_probe_and_worker_restart_block() -> None:
    report = _report()
    report["mixed_burst"]["worker:big-first"]["probes_ok"] = 0
    report["mixed_burst"]["worker:big-first"]["worker_restarts"] = 1
    reasons = _reasons(report)
    assert any("probe after the burst" in r for r in reasons)
    assert any("worker restarted" in r for r in reasons)


def test_oversized_payload_changed_blocks() -> None:
    report = _report()
    report["mixed_burst"]["oneshot:big-last"]["oversized_unchanged"] = False
    assert any("oversized payload was not left unchanged" in r for r in _reasons(report))


# -- M25-M32 audit: every gate rule is mutated one field at a time -----------


def test_unexpected_transform_blocks() -> None:
    report = _report()
    report["workloads"]["short_pass"]["sequential"]["worker"]["unexpected_transforms"] = [
        "short_pass/sequential/worker/legacy/trial0/#0"
    ]
    assert any("unexpected transform" in r for r in _reasons(report))


def test_negative_counts_are_incomplete() -> None:
    report = _report()
    arm = report["workloads"]["nested_data"]["sequential"]["worker"]
    arm["transforms_expected"] = -1
    arm["transforms_verified"] = -1
    assert any("negative" in r for r in _reasons(report))
    assert set(_all_status(report).values()) == {"insufficient evidence"}


def test_inconsistent_percentiles_are_incomplete() -> None:
    report = _report()
    arm = report["workloads"]["nested_data"]["sequential"]["worker"]
    arm["p50_ms"] = 30.0
    arm["p95_ms"] = 20.0
    assert any("percentile" in r for r in _reasons(report))


def test_unproven_visible_meaning_is_incomplete() -> None:
    report = _report()
    arm = report["workloads"]["nested_data"]["sequential"]["worker"]
    arm["visible_meaning_unproven"] = ["x:#0:missing-visible-text"]
    assert any("visible meaning unproven" in r for r in _reasons(report))


def test_missing_v1_hook_run_is_incomplete() -> None:
    report = _report()
    del report["hook_runs"]["tool.execute.after"]
    assert any("hook run tool.execute.after" in r for r in _reasons(report))


def test_unknown_renderer_arm_is_rejected() -> None:
    report = _report()
    report["renderer_matrix"]["nested_data"]["oneshot:extra"] = _summary()
    assert any("unexpected renderer arm" in r for r in _reasons(report))


def test_two_faults_keep_both_reasons() -> None:
    report = _report()
    report["workloads"]["nested_data"]["sequential"]["worker"]["unique_keys"] = 599
    report["workloads"]["nested_data"]["sequential"]["worker"]["recovery_failed"] = ["x:#0"]
    reasons = _reasons(report)
    assert any("duplicate or absent request IDs" in r for r in reasons)
    assert any("recovery mismatch" in r for r in reasons)


def test_stale_candidate_digest_is_incomplete() -> None:
    report = _report()
    assert _reasons(report) == []
    report["versions"]["diff_digest"] = "e" * 64
    assert any("diff_digest" in r and "trusted context" in r for r in _reasons(report))


def test_report_roundtrip_through_the_real_writer() -> None:
    import json

    report = _report()
    text = BENCH._serialize_report(report)
    again = json.loads(text)
    assert again == report
    assert _reasons(again) == _reasons(report)


def test_context_tables_body_association_blocks() -> None:
    report = _report()
    report["context_tables"]["bodies_associated"] = False
    assert any("body association" in r for r in _reasons(report))
