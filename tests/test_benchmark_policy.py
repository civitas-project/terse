"""R1 benchmark addendum: sequential, bounded, evidence-driven measurement."""

from __future__ import annotations

import importlib.util
import json
import math
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_policy", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load()


def _load_fixture() -> Any:
    spec = importlib.util.spec_from_file_location(
        "benchmark_policy_qualification_fixture",
        REPO / "tests" / "test_benchmark_qualification.py",
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


FIXTURE = _load_fixture()


def _policy(**overrides: Any) -> dict[str, Any]:
    policy: dict[str, Any] = {
        "schema_version": 1,
        "policy_id": "test-policy",
        "decision_owner": "test-owner",
        "baseline": "oneshot",
        "candidate": "worker",
        "supported_cells": [
            "short_pass/p50_delta",
            "short_pass/p95_ratio",
            "short_pass/fallback_delta",
        ],
        "metrics": {
            "p50_delta": {
                "estimand": "median latency difference candidate - baseline",
                "limit": 0.0,
                "strict": True,
            },
            "p95_ratio": {
                "estimand": "p95 latency ratio candidate / baseline",
                "limit": 1.25,
                "strict": False,
            },
            "fallback_delta": {
                "estimand": "fallback rate difference candidate - baseline",
                "limit": 0.05,
                "strict": False,
            },
        },
        "family_alpha": 0.05,
        "error_allocation": {
            "short_pass/p50_delta": 0.01,
            "short_pass/p95_ratio": 0.02,
            "short_pass/fallback_delta": 0.02,
        },
        "method": "dkw-cdf-sequential",
        "assumptions": ["matched blocks are independent and identically distributed"],
        "looks": {"schedule": "every-block", "spending": "alpha/(k*(k+1))"},
        "environment_controls": {},
        "cost_caps": {
            "max_blocks_per_cell": 100,
            "max_requests": 10_000,
            "max_process_starts": 5_000,
            "max_wall_seconds": 60,
        },
        "invalidation_keys": [
            "source",
            "bridge",
            "fixtures",
            "runtime",
            "environment",
            "workloads",
            "oracle",
            "configuration",
            "policy",
        ],
    }
    policy.update(overrides)
    return policy


def _blocks(
    count: int,
    *,
    baseline: float = 100.0,
    candidate: float = 50.0,
    per_run: int = 20,
    unchanged_baseline: int = 10,
    unchanged_candidate: int = 10,
    failures: dict[str, int] | None = None,
) -> list[dict[str, Any]]:
    raw: list[dict[str, Any]] = []
    for index in range(count):
        arms: dict[str, Any] = {}
        for arm, center, unchanged in (
            ("oneshot", baseline, unchanged_baseline),
            ("worker", candidate, unchanged_candidate),
        ):
            samples = [center + ((step * 7) % 11) for step in range(per_run)]
            arms[arm] = {
                "samples": samples,
                "requests": per_run,
                "warmup_requests": 1,
                "unchanged": unchanged,
                "failures": (failures or {}).get(arm, 0),
                "process_starts": 1,
                "wall_s": 0.01,
            }
        raw.append(
            {
                "block": index,
                "order": ["oneshot", "worker"] if index % 2 == 0 else ["worker", "oneshot"],
                "arms": arms,
                "representative_ordinal": BENCH._representative(index, per_run),
            }
        )
    return raw


def _evidence(
    raw: list[dict[str, Any]],
    policy: dict[str, Any],
    *,
    metrics: tuple[str, ...] = ("p50_delta",),
) -> dict[str, Any]:
    parsed = BENCH._parse_blocks(raw)
    cells: dict[str, Any] = {"short_pass": {}}
    ledger: list[dict[str, Any]] = []
    for metric in metrics:
        cell = f"short_pass/{metric}"
        decision = BENCH._cell_status(
            metric, parsed, policy["error_allocation"][cell], "oneshot", "worker"
        )
        decision["dependencies"] = BENCH._cell_dependencies("short_pass", policy)
        cells["short_pass"][metric] = decision
        ledger.extend(
            {"cell": cell, "look": look["look"], "delta": look["delta"]}
            for look in decision["looks"]
        )
    requests = sum(
        arm["requests"] + arm["warmup_requests"] for block in raw for arm in block["arms"].values()
    )
    starts = sum(arm["process_starts"] for block in raw for arm in block["arms"].values())
    wall = sum(arm["wall_s"] for block in raw for arm in block["arms"].values())
    return {
        "kind": "worker-paired-evidence",
        "schema_version": BENCH.EVIDENCE_SCHEMA_VERSION,
        "mode": "qualify",
        "decision_id": BENCH._decision_id(policy),
        "blocks": {"short_pass": raw},
        "cells": cells,
        "alpha_ledger": ledger,
        "budget": {
            "declared": policy["cost_caps"],
            "used": {
                "blocks": len(raw),
                "requests": requests,
                "process_starts": starts,
                "wall_seconds": wall,
            },
        },
        "sustained_run": {"requests": 200},
    }


# -- policy schema -----------------------------------------------------------


def test_policy_template_is_not_a_policy() -> None:
    policy, problems = BENCH.validate_policy(BENCH.policy_template())
    assert policy is None
    assert any("family_alpha" in problem for problem in problems)
    assert any("max_wall_seconds" in problem for problem in problems)


def test_valid_policy_is_accepted() -> None:
    policy, problems = BENCH.validate_policy(_policy())
    assert policy is not None and problems == []


def test_missing_risk_choice_is_never_filled_silently() -> None:
    data = _policy()
    del data["family_alpha"]
    policy, problems = BENCH.validate_policy(data)
    assert policy is None
    assert any("family_alpha" in problem for problem in problems)


def test_error_allocation_cannot_exceed_family_alpha() -> None:
    policy, problems = BENCH.validate_policy(
        _policy(
            error_allocation={
                "short_pass/p50_delta": 0.04,
                "short_pass/p95_ratio": 0.04,
                "short_pass/fallback_delta": 0.04,
            }
        )
    )
    assert policy is None
    assert any("above family_alpha" in problem for problem in problems)


def test_product_limits_cannot_be_loosened_by_policy() -> None:
    data = _policy()
    data["metrics"]["p95_ratio"]["limit"] = 2.0
    policy, problems = BENCH.validate_policy(data)
    assert policy is None
    assert any("inherited product limit" in problem for problem in problems)


# -- inference: independent reference --------------------------------------


def test_dkw_matches_an_independent_reference_calculation() -> None:
    samples = [3.0, 1.0, 7.0, 2.0, 9.0, 4.0, 8.0, 5.0, 6.0, 10.0]
    quantile, delta = 0.50, 0.10
    epsilon = math.sqrt(math.log(2 / delta) / (2 * len(samples)))
    ordered = sorted(samples)
    expected_low = ordered[max(0, math.ceil((quantile - epsilon) * len(samples)) - 1)]
    expected_high = ordered[max(0, math.ceil((quantile + epsilon) * len(samples)) - 1)]
    assert BENCH._dkw_quantile(samples, quantile, delta) == (expected_low, expected_high)


def test_open_tail_is_not_clipped_to_the_maximum() -> None:
    samples = [float(value) for value in range(1, 11)]
    _low, high = BENCH._dkw_quantile(samples, 0.95, 0.50)
    assert high is None


def test_spending_sums_to_one_and_never_restarts() -> None:
    total = sum(BENCH._spend_fraction(look) for look in range(1, 1001))
    assert math.isclose(total, 1 - 1 / 1001)
    ledger = [
        {"cell": "short_pass/p50_delta", "look": 1, "delta": 0.01 * BENCH._spend_fraction(1)},
        {"cell": "short_pass/p50_delta", "look": 1, "delta": 0.01 * BENCH._spend_fraction(1)},
    ]
    assert any("repeats" in problem for problem in BENCH._ledger_problems(ledger, _policy()))


def test_alpha_ledger_delta_must_be_the_policy_spend() -> None:
    policy = _policy()
    ledger = [
        {
            "cell": "short_pass/p50_delta",
            "look": 1,
            "delta": policy["family_alpha"],
        }
    ]
    assert any(
        "is not the policy spend" in problem for problem in BENCH._ledger_problems(ledger, policy)
    )


# -- sequential decisions ----------------------------------------------------


def test_strong_improvement_passes_early() -> None:
    raw = _blocks(150, baseline=100.0, candidate=20.0)
    result = BENCH._cell_status("p50_delta", BENCH._parse_blocks(raw), 0.05, "oneshot", "worker")
    assert result["status"] == "PASS"
    assert len(result["looks"]) < len(raw)


def test_strong_regression_fails() -> None:
    raw = _blocks(30, baseline=20.0, candidate=100.0)
    result = BENCH._cell_status("p50_delta", BENCH._parse_blocks(raw), 0.05, "oneshot", "worker")
    assert result["status"] == "FAIL"


def test_overlapping_bounds_stay_unproven() -> None:
    raw = _blocks(100, baseline=100.0, candidate=100.0)
    result = BENCH._cell_status("p50_delta", BENCH._parse_blocks(raw), 0.01, "oneshot", "worker")
    assert result["status"] == "UNPROVEN"
    assert "contains the limit" in result["reason"]


def test_zero_denominator_leaves_p95_unresolved() -> None:
    raw = _blocks(20, baseline=0.0, candidate=10.0)
    result = BENCH._cell_status("p95_ratio", BENCH._parse_blocks(raw), 0.05, "oneshot", "worker")
    assert result["status"] == "UNPROVEN"


def test_p95_upper_rank_is_declared_unreachable_before_sampling() -> None:
    minimum = BENCH._minimum_blocks_for_finite_p95(0.02)
    assert minimum is not None and minimum > 100


def test_failed_request_is_retained_and_fails_the_cell() -> None:
    raw = _blocks(5, failures={"worker": 1})
    result = BENCH._cell_status("p50_delta", BENCH._parse_blocks(raw), 0.01, "oneshot", "worker")
    assert result["status"] == "FAIL"
    assert "failed request retained" in result["reason"]


# -- raw evidence integrity --------------------------------------------------


def test_duplicate_block_ids_are_rejected() -> None:
    raw = _blocks(3)
    raw[2]["block"] = 1
    assert any("has id" in problem for problem in BENCH._blocks_problems(raw))


def test_unbalanced_arm_order_is_rejected() -> None:
    raw = _blocks(4)
    for block in raw:
        block["order"] = ["oneshot", "worker"]
    assert any("not balanced" in problem for problem in BENCH._blocks_problems(raw))


def test_unequal_exposure_is_rejected() -> None:
    raw = _blocks(2)
    raw[0]["arms"]["worker"]["samples"].append(1.0)
    raw[0]["arms"]["worker"]["requests"] = 21
    assert any("unequal exposure" in problem for problem in BENCH._blocks_problems(raw))


def test_cherry_picked_representative_is_rejected() -> None:
    raw = _blocks(2)
    raw[0]["representative_ordinal"] = (raw[0]["representative_ordinal"] + 1) % 20
    assert any("predeclared draw" in problem for problem in BENCH._blocks_problems(raw))


def test_falsified_summary_is_rejected_from_raw_evidence() -> None:
    policy = _policy()
    raw = _blocks(20, baseline=100.0, candidate=100.0)
    evidence = _evidence(raw, policy)
    evidence["cells"]["short_pass"]["p50_delta"]["status"] = "PASS"
    result = BENCH._sequential_performance(evidence, policy)
    assert any("does not match raw evidence" in problem for problem in result["problems"])


def test_budget_must_reconcile_with_raw_blocks() -> None:
    policy = _policy()
    evidence = _evidence(_blocks(5), policy)
    evidence["budget"]["used"]["requests"] += 1
    result = BENCH._sequential_performance(evidence, policy)
    assert any("do not match raw blocks" in problem for problem in result["problems"])


def test_missing_cell_is_unproven_not_skipped() -> None:
    policy = _policy()
    evidence = _evidence(_blocks(5), policy, metrics=("p50_delta",))
    result = BENCH._sequential_performance(evidence, policy)
    assert result["cells"]["short_pass/p95_ratio"]["status"] == "UNPROVEN"
    assert any(
        "short_pass/p95_ratio" in reason and "missing" in reason for reason in result["problems"]
    )


# -- reuse and invalidation --------------------------------------------------


def test_reuse_requires_unchanged_dependencies() -> None:
    policy = _policy()
    raw = _blocks(3, baseline=100.0, candidate=20.0)
    previous = _evidence(raw, policy)
    previous["cells"]["short_pass"]["p50_delta"]["status"] = "PASS"
    reusable = BENCH._reusable_cells(previous, policy, "short_pass", ["short_pass/p50_delta"])
    assert "short_pass/p50_delta" in reusable
    changed = _policy(policy_id="different-policy")
    assert BENCH._reusable_cells(previous, changed, "short_pass", ["short_pass/p50_delta"]) == {}


def test_dependency_identity_must_match_before_resume() -> None:
    policy = _policy()
    declared = BENCH._dependency_identity(policy)
    assert BENCH._dependency_problems(declared, policy) == []
    changed = dict(declared, bridge="0" * 64)
    assert any("bridge" in problem for problem in BENCH._dependency_problems(changed, policy))


def test_stale_reuse_is_rejected_with_a_dependency_trace() -> None:
    policy = _policy()
    raw = _blocks(3, baseline=100.0, candidate=20.0)
    evidence = _evidence(raw, policy)
    evidence["cells"]["short_pass"]["p50_delta"].update(
        {
            "status": "PASS",
            "reused": True,
            "dependencies": BENCH._cell_dependencies("short_pass", policy),
            "original_revision": "0" * 40,
            "source_evidence_sha256": "a" * 64,
        }
    )
    changed = _policy(policy_id="different-policy")
    result = BENCH._sequential_performance(evidence, changed)
    assert any("reused evidence does not match" in problem for problem in result["problems"])


# -- CLI modes ---------------------------------------------------------------


def test_bare_invocation_plans_without_a_benchmark_subprocess(
    monkeypatch: Any, capsys: Any
) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a benchmark subprocess was started in plan mode")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    assert BENCH.main(["--json"]) == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["kind"] == "worker-paired-plan"
    assert plan["benchmark_subprocesses_started"] == 0
    assert plan["policy"]["valid"] is False
    assert any("no validated policy" in item for item in plan["deferred_work"])


def test_plan_reports_unreachable_p95_instead_of_running_it(tmp_path: Path) -> None:
    policy_file = tmp_path / "policy.json"
    policy_file.write_text(json.dumps(_policy()))
    plan = BENCH._build_plan(_policy(), [], None, None, str(policy_file))
    assert any("upper p95 rank unreachable" in item for item in plan["deferred_work"])
    assert plan["budgets"]["max_blocks_per_cell"] == 100


def test_smoke_is_explicitly_nonqualifying_and_counts_cost(monkeypatch: Any) -> None:
    def fake_run(
        _work: Path,
        _ws: Path,
        _python: str,
        transport: str,
        _inputs: list[str],
        **_kwargs: Any,
    ) -> dict[str, Any]:
        record = {
            "run": "run-0000",
            "phase": "smoke",
            "workload": "short_pass",
            "trial": 0,
            "hook": "execute.after",
            "transport": transport,
            "renderer": "legacy",
            "ordinal": 0,
            "warmup": False,
            "probe": False,
            "latencyMs": 1.0,
            "changed": False,
            "outcome": "success",
            "blobCandidates": [],
        }
        return {
            "records": [record],
            "process_starts": 1,
            "peak_rss_kb": 1,
            "rss_growth_kb": 0,
            "wall_s": 0.01,
        }

    monkeypatch.setattr(BENCH, "_run_bridge", fake_run)
    monkeypatch.setattr(BENCH, "_verify_run", lambda *_args, **_kwargs: None)
    smoke = BENCH._collect_smoke(
        Path("/tmp"),
        Path("/tmp"),
        "python",
        {"short_pass": "2 passed\n"},
        Path("/tmp/starts.log"),
        {},
        "short_pass",
    )
    assert smoke["nonqualifying"] is True
    assert smoke["workload"] == "short_pass"
    assert set(smoke["arms"]) == {"oneshot", "worker"}
    assert smoke["requests"] == {"measured": 2, "warmup": 0}
    assert smoke["process_starts"] == 2


def test_legacy_pair_count_is_gone_from_policy() -> None:
    assert not hasattr(BENCH, "MIN_PAIRS")


def test_fixed_count_diagnostic_cannot_qualify() -> None:
    report = FIXTURE._report()
    report["kind"] = "worker-paired-benchmark"
    report["schema_version"] = BENCH.QUALIFICATION_SCHEMA_VERSION
    report["diagnostic_only"] = True
    report.pop("mode", None)
    result = BENCH.qualification(report)
    assert set(entry["status"] for entry in result["configurations"].values()) == {
        "insufficient evidence"
    }
    assert any("no promotion authority" in reason for reason in result["reasons"])


def test_environment_control_is_enforced(monkeypatch: Any) -> None:
    policy = _policy(environment_controls={"TERSE_LIVE_EVAL": "unset"})
    monkeypatch.setenv("TERSE_LIVE_EVAL", "1")
    assert any(
        "must be unset" in problem for problem in BENCH._environment_control_problems(policy)
    )


def test_qualify_without_policy_is_explicitly_unproven(monkeypatch: Any, capsys: Any) -> None:
    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("sampling started without a policy")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    assert BENCH.main(["--mode", "qualify", "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "UNPROVEN"
    assert any("policy" in reason for reason in output["reasons"])


def test_malformed_policy_stops_before_sampling(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    path = tmp_path / "policy.json"
    path.write_text(json.dumps({"schema_version": 1}))

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("sampling started with an invalid policy")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    assert BENCH.main(["--mode", "qualify", "--policy", str(path), "--json"]) == 1
    output = json.loads(capsys.readouterr().out)
    assert output["status"] == "UNPROVEN"
    assert any("family_alpha" in reason for reason in output["reasons"])


def _fake_bridge_run(
    _work: Path,
    _ws: Path,
    _python: str,
    transport: str,
    _inputs: list[str],
    **_kwargs: Any,
) -> dict[str, Any]:
    records = [
        {
            "run": "run-0000",
            "phase": "sequential",
            "workload": "short_pass",
            "trial": 0,
            "hook": "execute.after",
            "transport": transport,
            "renderer": "legacy",
            "ordinal": ordinal,
            "warmup": ordinal == 0,
            "probe": False,
            "latencyMs": 1.0 + (ordinal % 3),
            "changed": False,
            "outcome": "success",
            "blobCandidates": [],
        }
        for ordinal in range(len(_inputs) + 1)
    ]
    return {
        "records": records,
        "process_starts": 1,
        "peak_rss_kb": 1,
        "rss_growth_kb": 0,
        "wall_s": 0.01,
    }


def test_deadline_is_a_monotonic_bound(monkeypatch: Any) -> None:
    budget = {
        "deadline": 100.0,
        "used": {"requests": 0, "process_starts": 0},
        "declared": {"max_requests": 10, "max_process_starts": 10},
    }
    monkeypatch.setattr(BENCH.time, "monotonic", lambda: 99.0)
    assert BENCH._budget_stop(budget, 1, 1) is None
    monkeypatch.setattr(BENCH.time, "monotonic", lambda: 100.0)
    assert BENCH._budget_stop(budget, 1, 1) == "monotonic deadline reached"


def test_exhausted_budget_starts_no_work(monkeypatch: Any) -> None:
    policy = _policy(
        cost_caps={
            "max_blocks_per_cell": 100,
            "max_requests": 1,
            "max_process_starts": 1,
            "max_wall_seconds": 60,
        }
    )

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("a block was started with an exhausted budget")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    result = BENCH._collect_sequential(
        Path("/tmp"),
        Path("/tmp"),
        "python",
        {"short_pass": "2 passed\n"},
        Path("/tmp/starts.log"),
        {},
        policy,
        None,
        None,
    )
    assert result["blocks"].get("short_pass", []) == []
    assert result["stop"]["short_pass"] == "request budget exhausted"


def test_resume_continues_the_alpha_ledger(monkeypatch: Any) -> None:
    policy = _policy(
        supported_cells=["short_pass/p50_delta"],
        error_allocation={"short_pass/p50_delta": 0.01},
    )
    resume = _evidence(_blocks(1), policy, metrics=("p50_delta",))
    monkeypatch.setattr(BENCH, "_run_bridge", _fake_bridge_run)
    monkeypatch.setattr(BENCH, "_verify_run", lambda *_args, **_kwargs: None)
    result = BENCH._collect_sequential(
        Path("/tmp"),
        Path("/tmp"),
        "python",
        {"short_pass": "2 passed\n"},
        Path("/tmp/starts.log"),
        {},
        policy,
        None,
        resume,
    )
    looks = result["cells"]["short_pass"]["p50_delta"]["looks"]
    assert len(result["blocks"]["short_pass"]) == policy["cost_caps"]["max_blocks_per_cell"]
    assert looks[1]["spent"] == looks[0]["delta"] + looks[1]["delta"]
    assert len(result["alpha_ledger"]) == len(looks)


def test_conflicting_modes_are_rejected() -> None:
    for argv in (
        ["--quick", "--pairs", "5"],
        ["--quick", "--mode", "qualify"],
        ["--pairs", "0"],
        ["--pairs", "5", "--mode", "plan"],
        ["--mode", "smoke"],
        ["--workload", "short_pass"],
    ):
        with pytest.raises(SystemExit):
            BENCH.main(argv)
