"""M33-M40 qualification contract: malformed evidence and historical replay."""

from __future__ import annotations

import copy
import hashlib
import importlib.util
import json
import sys
from pathlib import Path
from typing import Any

REPO = Path(__file__).resolve().parent.parent
HISTORICAL = REPO / "docs" / "audit" / "m25-m32" / "results" / "worker_paired-30pairs.json"
HISTORICAL_SHA256 = "591fa889fd68b45d6c5b1530057390aa0b9d75eff84cbde43376c401993b9a9e"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_gate", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load()


def historical() -> dict[str, Any]:
    return json.loads(HISTORICAL.read_text())


def mutate(report: dict[str, Any], path: str, updates: dict[str, Any]) -> dict[str, Any]:
    changed = copy.deepcopy(report)
    target: Any = changed
    for part in path.split("/"):
        target = target[part]
    for key, value in updates.items():
        if value is None:
            target.pop(key, None)
        else:
            target[key] = value
    return json.loads(BENCH._serialize_report(changed))


def reasons(report: dict[str, Any], **kwargs: Any) -> list[str]:
    return BENCH.qualification(report, **kwargs)["reasons"]


def statuses(report: dict[str, Any]) -> dict[str, str]:
    return {
        name: entry["status"]
        for name, entry in BENCH.qualification(report)["configurations"].items()
    }


def test_historical_fixture_is_bound_to_a_frozen_digest() -> None:
    assert hashlib.sha256(HISTORICAL.read_bytes()).hexdigest() == HISTORICAL_SHA256
    report = historical()
    assert report["versions"]["diff_digest"] == (
        "1efc5bd0e41fc36ecb4750beb99c9a9886707604d0a34e5d997473d60d8e82a0"
    )


def test_historical_combined_control_still_qualifies_in_scope() -> None:
    report = historical()
    result = BENCH.qualification(report, expected_digest=report["versions"]["diff_digest"])
    assert {entry["status"] for entry in result["configurations"].values()} == {"qualified"}
    assert result["reasons"] == []
    assert result["defaults_changed"] is False
    assert "no task-quality claim" in result["scope"]


def test_historical_replay_cannot_authorize_the_current_candidate() -> None:
    report = historical()
    result = BENCH.qualification(report, expected_digest="0" * 64)
    assert set(result["configurations"]) == {
        "worker_legacy",
        "adaptive_oneshot",
        "adaptive_worker",
        "combined",
    }
    assert any("candidate digest" in reason for reason in result["reasons"])


def _fresh_report() -> dict[str, Any]:
    """Independently bound synthetic report: the provenance is real, the
    measurements are synthetic, so semantic mutations stay the only variable."""
    spec = importlib.util.spec_from_file_location(
        "qualification_fixture_for_contract", REPO / "tests" / "test_benchmark_qualification.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return json.loads(BENCH._serialize_report(module._report()))


def test_freshly_bound_synthetic_evidence_is_semantically_mutated() -> None:
    fresh = _fresh_report()
    assert reasons(fresh) == []
    partial = mutate(
        fresh,
        "workloads/verbose_test_failure/burst/worker",
        {"recovery_checked": 1, "recovery_verified": 1},
    )
    assert any("recovery checked" in reason for reason in reasons(partial))
    assert not any("trusted context" in reason for reason in reasons(partial))
    no_seed = mutate(fresh, "versions", {"seed": None})
    assert any("seed" in reason for reason in reasons(no_seed))
    assert not any("candidate digest" in reason for reason in reasons(no_seed))


def test_each_frozen_mutation_is_rejected_for_its_reason() -> None:
    report = historical()
    mixed = next(iter(report["mixed_burst"]))
    cases = [
        (
            "workloads/verbose_test_failure/burst/worker",
            {"recovery_checked": 1, "recovery_verified": 1},
            "recovery checked",
        ),
        (
            "workloads/verbose_test_failure/burst/worker",
            {"recovery_checked": 1.5, "recovery_verified": 1.5},
            "recovery_checked",
        ),
        (
            "workloads/verbose_test_failure/burst/worker",
            {"outcomes": {"success": 0, "error": 0}},
            "outcomes do not reconcile",
        ),
        (
            "workloads/verbose_test_failure/burst/worker",
            {"visible_meaning_failed": None, "visible_meaning_unproven": None},
            "visible_meaning_failed",
        ),
        (
            "workloads/verbose_test_failure/sequential/worker",
            {"p95_ms": None},
            "p95_ms",
        ),
        ("versions", {"terse_head": "0" * 40}, "does not resolve"),
        ("versions", {"seed": None}, "seed"),
        (
            "workloads/verbose_test_failure/burst/worker",
            {"unexpected_transforms": ["fake"]},
            "unexpected transform",
        ),
        ("context_tables", {"bodies_associated": False}, "body association"),
        (
            "hook_runs/tool.execute.after",
            {"visible_meaning_failed": ["bad"]},
            "changed visible meaning",
        ),
        (
            "renderer_matrix/precision_json/worker:adaptive",
            {"requests": 0, "unique_keys": 0},
            "no measured requests",
        ),
        (
            "workloads/verbose_test_failure/burst/worker",
            {"transforms_verified": 31},
            "expected transform did not succeed",
        ),
        ("mixed_burst/" + mixed, {"probes": 0, "probes_ok": 0}, "planned probe missing"),
    ]
    for path, updates, expected in cases:
        changed = mutate(report, path, updates)
        found = reasons(changed)
        assert any(expected in reason for reason in found), (path, updates, found)


def test_five_vs_one_recovery_is_rejected_but_legacy_control_stays() -> None:
    changed = mutate(
        _fresh_report(),
        "renderer_matrix/precision_json/worker:adaptive",
        {
            "requests": 5,
            "unique_keys": 5,
            "transformed": 5,
            "transforms_expected": 5,
            "transforms_verified": 5,
            "recovery_checked": 1,
            "recovery_verified": 1,
            "outcomes": {"success": 5, "error": 0},
        },
    )
    status = statuses(changed)
    assert status["worker_legacy"] == "qualified"
    assert status["adaptive_worker"] == "unqualified"
    assert status["combined"] == "unqualified"
    assert any("recovery checked 1 of 5" in reason for reason in reasons(changed))


def test_missing_latency_is_structured_not_a_crash() -> None:
    changed = mutate(
        historical(), "workloads/verbose_test_failure/sequential/worker", {"p95_ms": None}
    )
    result = BENCH.qualification(changed)
    assert result["configurations"]["combined"]["status"] == "insufficient evidence"
    assert any("p95_ms" in reason for reason in result["reasons"])


def test_invalid_timings_are_rejected_without_crashing() -> None:
    for value in (float("nan"), float("inf"), -1.0):
        changed = mutate(
            historical(), "workloads/verbose_test_failure/sequential/worker", {"p50_ms": value}
        )
        assert any("p50_ms" in reason for reason in reasons(changed)), value


def test_cli_verdict_reflects_qualification_but_not_quick_collection() -> None:
    qualified = {
        "configurations": {
            name: {"status": "qualified"}
            for name in ("worker_legacy", "adaptive_oneshot", "adaptive_worker", "combined")
        }
    }
    assert BENCH.verdict_exit_code(qualified, quick=False) == 0
    unqualified = copy.deepcopy(qualified)
    unqualified["configurations"]["combined"]["status"] = "unqualified"
    assert BENCH.verdict_exit_code(unqualified, quick=False) == 1
    assert BENCH.verdict_exit_code(unqualified, quick=True) == 0
    assert BENCH.verdict_exit_code({}, quick=False) == 1
    assert BENCH.verdict_exit_code({}, quick=True) == 0
