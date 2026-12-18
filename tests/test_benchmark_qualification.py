"""M15: the benchmark qualification gate rejects every bad result class."""

from __future__ import annotations

import importlib.util
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent


def _load_benchmark() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_bench", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


BENCH = _load_benchmark()


def _summary(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "requests": 5,
        "p50_ms": 10.0,
        "p95_ms": 20.0,
        "transformed": 5,
        "fallback_rate": 0.0,
        "recovery_failed": [],
        "recovery_verified": 5,
        "unexpected_fallback": False,
    }
    base.update(overrides)
    return base


def _report() -> dict[str, Any]:
    return {
        "workloads": {
            "w": {
                "sequential": {
                    "oneshot": _summary(p50_ms=12.0),
                    "worker": _summary(p50_ms=10.0),
                },
                "burst": {"oneshot": _summary(), "worker": _summary()},
            }
        },
        "renderer_matrix": {"nested_data": {"worker:adaptive": _summary()}},
        "mixed_burst": {"worker": {"oversized_passed_through": True, "recovery_failed": []}},
        "sustained_run": {"process_starts": 1, "rss_growth_kb": 100},
    }


def test_clean_report_qualifies() -> None:
    assert BENCH.qualification_reasons(_report()) == []


def test_quick_run_never_qualifies() -> None:
    assert "quick run cannot qualify a default" in BENCH.qualification_reasons(
        _report(), quick=True
    )


def test_failed_recovery_blocks_qualification() -> None:
    report = _report()
    report["workloads"]["w"]["sequential"]["worker"]["recovery_failed"] = ["blob:" + "0" * 64]
    assert any("recovery mismatch" in r for r in BENCH.qualification_reasons(report))


def test_unexpected_fallback_blocks_qualification() -> None:
    report = _report()
    report["workloads"]["w"]["sequential"]["oneshot"]["unexpected_fallback"] = True
    assert any("unexpected fallback" in r for r in BENCH.qualification_reasons(report))


def test_lost_adaptive_neighbor_blocks_qualification() -> None:
    report = _report()
    report["renderer_matrix"]["nested_data"]["worker:adaptive"]["transformed"] = 0
    assert any("lost every eligible result" in r for r in BENCH.qualification_reasons(report))


def test_mixed_burst_loss_blocks_qualification() -> None:
    report = _report()
    report["mixed_burst"]["worker"]["oversized_passed_through"] = False
    assert any("mixed burst" in r for r in BENCH.qualification_reasons(report))


def test_worker_restart_and_rss_growth_block_qualification() -> None:
    report = _report()
    report["sustained_run"] = {"process_starts": 3, "rss_growth_kb": 40_000}
    reasons = BENCH.qualification_reasons(report)
    assert any("process starts" in r for r in reasons)
    assert any("RSS grew" in r for r in reasons)


def test_p95_regression_and_fallback_increase_block_qualification() -> None:
    report = _report()
    report["workloads"]["w"]["sequential"]["worker"]["p95_ms"] = 30.0
    report["workloads"]["w"]["sequential"]["worker"]["fallback_rate"] = 0.5
    reasons = BENCH.qualification_reasons(report)
    assert any("p95 regression" in r for r in reasons)
    assert any("fallback rate higher" in r for r in reasons)
