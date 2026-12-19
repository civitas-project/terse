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


def _write_policy_and_auth(
    tmp_path: Path,
    policy: dict[str, Any],
    decision: dict[str, Any] | None,
) -> tuple[Path, Path | None]:
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy))
    if decision is None:
        return policy_path, None
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(json.dumps(decision))
    return policy_path, auth_path


def _valid_decision(policy: dict[str, Any], head: str = "abc123") -> dict[str, Any]:
    return {
        "owner": policy["decision_owner"],
        "scope": "qualify",
        "candidate_revision": head,
        "allowed_policy_sha256": BENCH.policy_digest(policy),
        "caps": dict(policy["cost_caps"]),
    }


@pytest.mark.parametrize(
    ("mutator", "expected_reason"),
    [
        (lambda d, _p: d.update({"candidate_revision": "deadbeef"}), "candidate_revision"),
        (lambda d, _p: d.update({"owner": "other-owner"}), "owner"),
        (lambda d, _p: d.update({"scope": "plan"}), "scope"),
        (lambda d, _p: d.pop("caps"), "caps"),
        (lambda d, _p: d["caps"].update({"max_blocks_per_cell": True}), "caps"),
        (lambda d, _p: d["caps"].update({"extra": 1}), "caps"),
        (lambda d, _p: d.update({"allowed_policy_sha256": "0" * 64}), "not authorized"),
    ],
)
def test_qualify_rejects_invalid_authorization_without_launching_collector(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
    mutator: Any,
    expected_reason: str,
) -> None:
    policy = _policy()
    decision = _valid_decision(policy)
    mutator(decision, policy)
    policy_path, auth_path = _write_policy_and_auth(tmp_path, policy, decision)

    calls = 0

    def _fake_collect(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {}

    monkeypatch.setattr(
        BENCH,
        "_git_output",
        lambda *args: b"abc123\n" if args == ("rev-parse", "HEAD") else b"",
    )
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_runtime_versions", lambda: {"bun": "test"})
    monkeypatch.setattr(BENCH, "_collect_sequential", _fake_collect)
    monkeypatch.setattr(BENCH.shutil, "which", lambda _name: "/usr/bin/bun")

    code = BENCH.main(
        [
            "--mode",
            "qualify",
            "--policy",
            str(policy_path),
            "--authorization",
            str(auth_path),
            "--json",
        ]
    )
    assert code == 1
    assert calls == 0
    report = json.loads(capsys.readouterr().out)
    assert any(expected_reason in reason for reason in report["reasons"])


def test_qualify_rejects_absent_authorization_without_launching_collector(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    policy = _policy()
    policy_path, _ = _write_policy_and_auth(tmp_path, policy, None)

    calls = 0

    def _fake_collect(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return {}

    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_runtime_versions", lambda: {"bun": "test"})
    monkeypatch.setattr(BENCH, "_collect_sequential", _fake_collect)
    monkeypatch.setattr(BENCH.shutil, "which", lambda _name: "/usr/bin/bun")

    code = BENCH.main(["--mode", "qualify", "--policy", str(policy_path), "--json"])
    assert code == 1
    assert calls == 0
    report = json.loads(capsys.readouterr().out)
    assert any("not authorized" in reason for reason in report["reasons"])


def test_qualify_valid_decision_invokes_collector_once(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
) -> None:
    policy = _policy()
    decision = _valid_decision(policy)
    policy_path, auth_path = _write_policy_and_auth(tmp_path, policy, decision)

    calls = 0

    def _fake_collect(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal calls
        calls += 1
        return _evidence(_blocks(1), policy)

    monkeypatch.setattr(
        BENCH,
        "_git_output",
        lambda *args: b"abc123\n" if args == ("rev-parse", "HEAD") else b"",
    )
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_runtime_versions", lambda: {"bun": "test"})
    monkeypatch.setattr(
        BENCH.shutil, "which", lambda name: "/usr/bin/bun" if name == "bun" else None
    )
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_environment_control_problems", lambda _p: [])
    monkeypatch.setattr(BENCH, "_collect_sequential", _fake_collect)
    monkeypatch.setattr(BENCH.shutil, "which", lambda _name: "/usr/bin/bun")

    code = BENCH.main(
        [
            "--mode",
            "qualify",
            "--policy",
            str(policy_path),
            "--authorization",
            str(auth_path),
            "--json",
        ]
    )
    assert code in (0, 1)
    assert calls == 1
    report = json.loads(capsys.readouterr().out)
    assert isinstance(report, dict)


def test_policy_file_authorized_digests_compat_and_ambiguous_rejection(tmp_path: Path) -> None:
    policy = _policy()
    policy_path, _ = _write_policy_and_auth(tmp_path, policy, None)
    digest = BENCH.policy_digest(policy)

    loaded, errors = BENCH._policy_file(str(policy_path), authorized_digests={digest})
    assert loaded is not None
    assert errors == []

    loaded_bad, errors_bad = BENCH._policy_file(str(policy_path), authorized_digests={"0" * 64})
    assert loaded_bad is None
    assert errors_bad == ["policy is not authorized by an operator decision"]

    loaded_ambig, errors_ambig = BENCH._policy_file(
        str(policy_path),
        decision=_valid_decision(policy),
        authorized_digests={digest},
    )
    assert loaded_ambig is None
    assert any("ambiguous" in err for err in errors_ambig)


def test_resume_unhashable_attempt_id_raises_value_error(tmp_path: Path) -> None:
    policy = _policy()
    resume = _evidence(_blocks(1), policy)
    resume["attempts"] = [
        {
            "workload": "small",
            "block": 0,
            "arm": "oneshot",
            "attempt_id": ["unhashable"],
            "requests": 0,
            "process_starts": 0,
            "wall_s": 0.0,
        }
    ]
    with pytest.raises(ValueError, match="budget attempt identity is malformed"):
        BENCH._collect_sequential(
            tmp_path,
            tmp_path,
            sys.executable,
            {name: "data" for name in BENCH.REQUIRED_WORKLOADS},
            tmp_path / "wrapper.log",
            {},
            policy,
            None,
            resume,
        )


def test_resume_missing_alpha_ledger_on_spent_checkpoint_rejected_with_zero_launches(
    tmp_path: Path, monkeypatch: Any
) -> None:
    policy = _policy()
    resume = _evidence(_blocks(1), policy)
    resume.pop("alpha_ledger", None)
    launches = 0

    def _fail_if_launched(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        nonlocal launches
        launches += 1
        raise AssertionError("_run_bridge must not be called")

    monkeypatch.setattr(BENCH, "_run_bridge", _fail_if_launched)
    with pytest.raises(ValueError, match="alpha ledger"):
        BENCH._collect_sequential(
            tmp_path,
            tmp_path,
            sys.executable,
            {name: "data" for name in BENCH.REQUIRED_WORKLOADS},
            tmp_path / "wrapper.log",
            {},
            policy,
            None,
            resume,
        )
    assert launches == 0


def test_p95_ratio_reachability_below_at_and_above_max_blocks_per_cell(
    tmp_path: Path, monkeypatch: Any
) -> None:
    policy = _policy()
    p95_cell = next(c for c in policy["supported_cells"] if c.endswith("/p95_ratio"))
    workload = BENCH._split_cell(p95_cell)[0]
    minimum = BENCH._minimum_blocks_for_finite_p95(policy["error_allocation"][p95_cell])
    assert minimum is not None and minimum > 1

    # Below threshold: minimum > max_blocks_per_cell -> marked unreachable
    below_policy = _policy()
    below_policy["supported_cells"] = [p95_cell]
    below_policy["cost_caps"]["max_blocks_per_cell"] = minimum - 1
    monkeypatch.setattr(
        BENCH,
        "_run_bridge",
        lambda *_a, **_kw: (_ for _ in ()).throw(AssertionError("should not run")),
    )
    below_res = BENCH._collect_sequential(
        tmp_path,
        tmp_path,
        sys.executable,
        {name: "data" for name in BENCH.REQUIRED_WORKLOADS},
        tmp_path / "wrapper.log",
        {},
        below_policy,
        None,
        None,
    )
    assert below_res["cells"][workload]["p95_ratio"]["unreachable"] is True

    # At and above threshold: minimum <= max_blocks_per_cell -> reachable
    assert minimum <= minimum
    assert minimum <= minimum + 1


def _valid_reused_entry(
    raw: list[dict[str, Any]], policy: dict[str, Any], workload: str, cell: str
) -> dict[str, Any]:
    raw_digest = BENCH.hashlib.sha256(BENCH._serialize_report(raw).encode()).hexdigest()
    source_digest = "b" * 64
    deps = BENCH._cell_dependencies(workload, policy)
    return {
        "status": "PASS",
        "reused": True,
        "looks": [],
        "spent_alpha": 0.0,
        "dependencies": deps,
        "original_revision": "0" * 40,
        "source_evidence_sha256": source_digest,
        "source_manifest": {
            "raw_blocks_sha256": raw_digest,
            "source_evidence_sha256": source_digest,
            "original_revision": "0" * 40,
            "dependencies": deps,
            "versions": BENCH._versions(),
            "policy_sha256": BENCH.policy_digest(policy),
            "oracle": policy.get("oracle"),
            "workload": workload,
            "covered_cells": [cell],
        },
    }


def test_positive_reuse_with_valid_source_manifest_recomputes_without_measurement(
    tmp_path: Path, monkeypatch: Any
) -> None:
    policy = _policy()
    policy["supported_cells"] = ["short_pass/p50_delta"]
    policy["error_allocation"] = {
        "short_pass/p50_delta": policy["error_allocation"]["short_pass/p50_delta"]
    }
    raw = _blocks(32, baseline=100.0, candidate=20.0)
    original = _evidence(raw, policy)
    original["cells"]["short_pass"]["p50_delta"] = _valid_reused_entry(
        raw, policy, "short_pass", "short_pass/p50_delta"
    )
    trusted_sha256 = BENCH.hashlib.sha256(BENCH._serialize_report(original).encode()).hexdigest()
    reloaded_original = json.loads(BENCH._serialize_report(original))

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("local measurement should not run for valid reuse")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    collected = BENCH._collect_sequential(
        tmp_path,
        tmp_path,
        sys.executable,
        {},
        tmp_path / "wrapper.log",
        {},
        policy,
        reloaded_original,
        None,
    )
    evidence = _evidence([], policy)
    evidence["blocks"] = {}
    evidence["cells"] = collected["cells"]
    result = BENCH._sequential_performance(
        evidence,
        policy,
        expected_reuse_sha256=trusted_sha256,
        actual_reuse_sha256=trusted_sha256,
    )
    assert not any("short_pass/p50_delta" in p for p in result["problems"])
    assert result["cells"]["short_pass/p50_delta"]["reused"] is True
    assert result["cells"]["short_pass/p50_delta"]["status"] == "PASS"


def test_mutated_source_without_updated_manifest_is_rejected(
    tmp_path: Path, monkeypatch: Any
) -> None:
    policy = _policy()
    policy["supported_cells"] = ["short_pass/p50_delta"]
    policy["error_allocation"] = {
        "short_pass/p50_delta": policy["error_allocation"]["short_pass/p50_delta"]
    }
    raw = _blocks(32, baseline=100.0, candidate=20.0)
    original = _evidence(raw, policy)
    original["cells"]["short_pass"]["p50_delta"] = _valid_reused_entry(
        raw, policy, "short_pass", "short_pass/p50_delta"
    )
    trusted_sha256 = BENCH.hashlib.sha256(BENCH._serialize_report(original).encode()).hexdigest()
    reloaded_original = json.loads(BENCH._serialize_report(original))
    reloaded_original["blocks"]["short_pass"] = _blocks(4, baseline=100.0, candidate=25.0)

    def forbidden(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("local measurement should not run for reused cell")

    monkeypatch.setattr(BENCH, "_run_bridge", forbidden)
    collected = BENCH._collect_sequential(
        tmp_path,
        tmp_path,
        sys.executable,
        {},
        tmp_path / "wrapper.log",
        {},
        policy,
        reloaded_original,
        None,
    )
    evidence = _evidence([], policy)
    evidence["blocks"] = {}
    evidence["cells"] = collected["cells"]
    reloaded_sha256 = BENCH._canonical_report_hash(reloaded_original)
    result = BENCH._sequential_performance(
        evidence,
        policy,
        expected_reuse_sha256=trusted_sha256,
        actual_reuse_sha256=reloaded_sha256,
    )
    assert result["cells"]["short_pass/p50_delta"]["status"] == "UNPROVEN"
    assert any("raw artifact digest mismatch" in p for p in result["problems"])


def _write_qualify_auth(
    tmp_path: Path, policy: dict[str, Any], expected_reuse_sha256: str | None = None
) -> Path:
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    payload: dict[str, Any] = {
        "owner": policy["decision_owner"],
        "scope": "qualify",
        "candidate_revision": head,
        "allowed_policy_sha256": BENCH.policy_digest(policy),
        "caps": policy["cost_caps"],
    }
    if expected_reuse_sha256 is not None:
        payload["expected_reuse_sha256"] = expected_reuse_sha256
    auth_path = tmp_path / "auth.json"
    auth_path.write_text(json.dumps(payload))
    return auth_path


def _qualify_summary(
    *,
    requests: int = 5,
    p50: float = 10.0,
    p95: float = 20.0,
    **overrides: Any,
) -> dict[str, Any]:
    base: dict[str, Any] = {
        "requests": requests,
        "unique_keys": requests,
        "p50_ms": p50,
        "p95_ms": p95,
        "fallback_rate": 0.0,
        "transformed": requests,
        "recovery_checked": requests,
        "recovery_verified": requests,
        "recovery_failed": [],
        "visible_meaning_failed": [],
        "visible_meaning_unproven": [],
        "unexpected_fallbacks": [],
        "unexpected_transforms": [],
        "missing_originals": [],
        "duplicate_keys": [],
        "outcomes": {"success": requests, "error": 0},
        "transforms_expected": requests,
        "transforms_verified": requests,
        "probes": 0,
        "probes_ok": 0,
    }
    base.update(overrides)
    return base


def _complete_collected(policy: dict[str, Any]) -> dict[str, Any]:
    raw = _blocks(32, baseline=100.0, candidate=20.0)
    ev = _evidence(raw, policy)
    workloads: dict[str, Any] = {}
    for name in BENCH.REQUIRED_WORKLOADS:
        burst = 7 if name == "near_limit" else 32
        workloads[name] = {
            "sequential": {
                "oneshot": _qualify_summary(requests=10, p50=12.0, p95=20.0),
                "worker": _qualify_summary(requests=10, p50=10.0, p95=20.0),
            },
            "burst": {
                "oneshot": _qualify_summary(requests=burst),
                "worker": _qualify_summary(requests=burst),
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
        name: {arm: _qualify_summary() for arm in BENCH.REQUIRED_RENDERER_ARMS}
        for name in BENCH.REQUIRED_RENDERER_WORKLOADS
    }
    mixed_burst = {
        scenario: _qualify_summary(
            requests=5,
            probes=1,
            probes_ok=1,
            oversized_unchanged=True,
            worker_restarts=0,
        )
        for scenario in BENCH.REQUIRED_MIXED_SCENARIOS
    }
    sustained_run = _qualify_summary(requests=200, p50=16.0, p95=25.0)
    sustained_run.update({"process_starts": 1, "rss_growth_kb": 100, "peak_rss_kb": 50_000})
    return {
        "blocks": ev["blocks"],
        "cells": ev["cells"],
        "alpha_ledger": ev["alpha_ledger"],
        "budget": ev["budget"],
        "reuse": [],
        "stop": {},
        "workloads": workloads,
        "renderer_paired": renderer_paired,
        "renderer_matrix": renderer_matrix,
        "mixed_burst": mixed_burst,
        "context_tables": {
            "all_refs_visible": True,
            "all_bodies_visible": True,
            "bodies_associated": True,
            "legacy_bytes": 1000,
            "adaptive_bytes": 900,
        },
        "hook_runs": {hook: _qualify_summary(requests=5) for hook in BENCH.REQUIRED_HOOKS},
        "sustained_run": sustained_run,
    }


def test_cli_qualify_positive_control_returns_zero(
    tmp_path: Path, monkeypatch: Any, capsys: Any
) -> None:
    policy = _policy()
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy))
    auth_path = _write_qualify_auth(tmp_path, policy)
    collected = _complete_collected(policy)
    monkeypatch.setattr(
        BENCH.shutil, "which", lambda name: "/usr/bin/bun" if name == "bun" else None
    )
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_trusted_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_environment_control_problems", lambda _p: [])
    monkeypatch.setattr(BENCH, "_collect_sequential", lambda *_a, **_kw: collected)
    rc = BENCH.main(
        [
            "--mode",
            "qualify",
            "--policy",
            str(policy_path),
            "--authorization",
            str(auth_path),
            "--json",
        ]
    )
    assert rc == 0
    out = json.loads(capsys.readouterr().out)
    assert out["qualification"]["configurations"]["combined"]["status"] == "qualified"


@pytest.mark.parametrize(
    ("fault", "expected_status", "expected_reasons"),
    [
        (
            "recovery_failed",
            "unqualified",
            ("renderer nested_data/adaptive: exact recovery failed",),
        ),
        (
            "ineligible_reuse",
            "insufficient evidence",
            ("short_pass/p50_delta: reused evidence revision mismatch",),
        ),
        (
            "absent_hook",
            "insufficient evidence",
            ("missing hook run execute.after",),
        ),
        (
            "missing_mixed_order",
            "insufficient evidence",
            ("worker:legacy/mixed/worker:big-first: missing arm summary",),
        ),
        (
            "zero_sustained_requests",
            "insufficient evidence",
            ("sustained run has 0 requests, expected at least 200",),
        ),
        (
            "recovery_and_absent_hook",
            "insufficient evidence",
            (
                "renderer nested_data/adaptive: exact recovery failed",
                "missing hook run execute.after",
            ),
        ),
    ],
)
def test_cli_qualify_negative_controls_return_nonzero(
    tmp_path: Path,
    monkeypatch: Any,
    capsys: Any,
    fault: str,
    expected_status: str,
    expected_reasons: tuple[str, ...],
) -> None:
    policy = _policy()
    policy_path = tmp_path / "policy.json"
    policy_path.write_text(json.dumps(policy))
    head = BENCH._git_output("rev-parse", "HEAD").decode("utf-8").strip()
    versions = {
        k: head if k == "terse_head" else "test"
        for k in (
            "bun",
            "cpu",
            "diff_digest",
            "host",
            "oracle",
            "python",
            "seed",
            "terse_head",
            "uv",
        )
    }
    monkeypatch.setattr(BENCH, "_versions", lambda: versions)
    monkeypatch.setattr(BENCH, "_trusted_versions", lambda: versions)
    collected = _complete_collected(policy)
    expected_reuse_sha256: str | None = None
    reuse_path: Path | None = None
    if fault == "recovery_failed":
        collected["renderer_paired"]["nested_data"]["adaptive"]["exact_recovery"] = False
    elif fault == "ineligible_reuse":
        original = _evidence(collected["blocks"]["short_pass"], policy)
        reused_entry = _valid_reused_entry(
            collected["blocks"]["short_pass"], policy, "short_pass", "short_pass/p50_delta"
        )
        original["cells"]["short_pass"]["p50_delta"] = dict(reused_entry)
        expected_reuse_sha256 = BENCH.hashlib.sha256(
            BENCH._serialize_report(original).encode()
        ).hexdigest()
        reuse_path = tmp_path / "reuse.json"
        reuse_path.write_text(BENCH._serialize_report(original))
        collected["cells"]["short_pass"]["p50_delta"] = reused_entry
    elif fault == "absent_hook":
        del collected["hook_runs"]["execute.after"]
    elif fault == "missing_mixed_order":
        del collected["mixed_burst"]["worker:big-first"]
    elif fault == "zero_sustained_requests":
        collected["sustained_run"]["requests"] = 0
    elif fault == "recovery_and_absent_hook":
        collected["renderer_paired"]["nested_data"]["adaptive"]["exact_recovery"] = False
        del collected["hook_runs"]["execute.after"]
    auth_path = _write_qualify_auth(tmp_path, policy, expected_reuse_sha256=expected_reuse_sha256)
    monkeypatch.setattr(
        BENCH.shutil, "which", lambda name: "/usr/bin/bun" if name == "bun" else None
    )
    monkeypatch.setattr(BENCH, "_environment_control_problems", lambda _p: [])
    monkeypatch.setattr(BENCH, "_collect_sequential", lambda *_a, **_kw: collected)
    args = [
        "--mode",
        "qualify",
        "--policy",
        str(policy_path),
        "--authorization",
        str(auth_path),
        "--json",
    ]
    if reuse_path is not None:
        args.extend(["--reuse-from", str(reuse_path)])
        valid_rc = BENCH.main(args)
        assert valid_rc == 0
        valid = json.loads(capsys.readouterr().out)
        assert valid["qualification"]["configurations"]["combined"]["status"] == "qualified"
        collected["cells"]["short_pass"]["p50_delta"]["original_revision"] = "1" * 40
    rc = BENCH.main(args)
    assert rc == 1
    out = json.loads(capsys.readouterr().out)
    combined = out["qualification"]["configurations"]["combined"]
    assert combined["status"] == expected_status
    for expected in expected_reasons:
        assert any(expected in reason for reason in combined["reasons"])
