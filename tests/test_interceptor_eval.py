"""Interceptor-specific matched evaluation: configuration, attribution, stops."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
from dataclasses import replace
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
CONFIG = REPO / "benchmarks" / "interceptor-pilot.toml"

_spec = importlib.util.spec_from_file_location(
    "eval_paired_interceptor", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def _interceptor_record(**overrides: object) -> str:
    record: dict[str, object] = {
        "request_id": "terse-1",
        "attempt_id": "1",
        "stream": False,
        "optimized_messages": 0,
        "bypassed_messages": 0,
        "provider_usage": None,
        "status_code": 200,
        "classification_ms": 1,
        "optimization_ms": None,
        "upstream_latency_ms": 5,
        "streaming_ms": None,
        "total_ms": 7,
        "stream_outcome": "complete",
        "error": None,
        "accounting_scope": ev.INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
    }
    record.update(overrides)
    return json.dumps(record)


def test_interceptor_pilot_is_matched_and_not_authorized() -> None:
    pilot = ev.load_pilot_config(CONFIG)
    assert pilot.interceptor is not None
    plan = pilot.interceptor
    assert plan.arm_configs == ("interceptor-observe", "interceptor-optimize")
    assert pilot.model == f"{plan.provider_id}/{plan.model_id}"
    assert pilot.model == "opencode/subq-savant-1.4-free"
    assert plan.recovery_surface == "mcp"
    assert pilot.planned_pairs() == [
        (task, trial) for task in pilot.tasks for trial in range(pilot.trials)
    ]
    assert pilot.planned_runs() == 18


def test_interceptor_dry_run_keeps_arm_configuration_equivalent() -> None:
    pilot = ev.load_pilot_config(CONFIG)
    selected = [t for t in ev.TASKS if t.task_id in set(pilot.tasks)]
    records = ev._dry_run_records(
        seed=pilot.seed,
        tasks=selected,
        trials=pilot.trials,
        arm_configs=ev._expected_arm_configs(pilot),
    )
    report = ev.build_report(
        records,
        model="dry-run-synthetic",
        mode="dry-run",
        harness_version="v2.5.1",
        planned_pairs={(r.task_id, r.trial) for r in records},
        seed=pilot.seed,
        pilot=pilot,
    )
    assert report["overall"]["predicates"]["configuration_equivalent"] == "ok"
    assert report["interceptor_experiment"]["baseline"] == "interceptor-observe"
    assert report["interceptor_experiment"]["treatment"] == "interceptor-optimize"
    assert report["interceptor_experiment"]["independent_tool_plugin"] is False
    assert report["ac14"] == "EXPERIMENTAL"


def test_interceptor_records_attribute_requests_and_preserve_gaps(tmp_path: Path) -> None:
    path = tmp_path / "intercept.jsonl"
    path.write_text(
        "\n".join(
            [
                _interceptor_record(
                    request_id="r1",
                    optimized_messages=2,
                    provider_usage={"single_count_total": 100},
                    optimization_ms=5,
                ),
                _interceptor_record(
                    request_id="r2",
                    optimization_ms=0,
                    stream_outcome="incomplete",
                    error="incomplete_stream",
                ),
                _interceptor_record(
                    request_id="r3",
                    status_code=None,
                    optimization_ms=None,
                    stream_outcome=None,
                    error="ConnectError",
                ),
                "{malformed",
            ]
        )
        + "\n"
    )
    measurement = ev._read_interceptor_records(path)
    assert measurement.requests == 3
    assert measurement.optimized_messages == 2
    assert measurement.provider_totals == (100,)
    assert measurement.provider_total == 100
    assert measurement.provider_missing == 2
    assert measurement.failed_requests == 2
    assert measurement.optimization_ms == 5
    assert measurement.optimization_active_records == 2
    assert measurement.optimization_inactive_records == 1
    assert measurement.request_ids == ("r1", "r2", "r3")
    assert measurement.stream_outcomes == {"complete": 1, "incomplete": 1}
    assert measurement.malformed_records == 1
    assert measurement.record_sha256

    record = ev.RunRecord(
        task_id="investigate-failure",
        arm="terse",
        trial=0,
        correct=True,
        total_tokens=57,
        coverage_events=1,
        missing_events=0,
        tool_calls=1,
        wall_s=0.1,
    )
    ev._attach_interceptor(record, measurement)
    assert record.interceptor_provider_total == 100
    assert record.interceptor_provider_missing == 2
    assert record.interceptor_failed_requests == 2
    assert record.interceptor_optimization_ms == 5
    assert record.interceptor_request_ids == ("r1", "r2", "r3")


def test_interceptor_arm_configuration_is_observed_not_labelled(tmp_path: Path) -> None:
    plan = ev.InterceptorPlan(
        upstream_url="https://upstream.test/v1/chat/completions",
        provider_id="opencode",
        model_id="subq-savant-1.4-free",
    )
    ev._write_interceptor_config(tmp_path, plan, 8765)
    record_path = tmp_path / ".terse" / "intercept.jsonl"
    record_path.parent.mkdir()

    record_path.write_text(_interceptor_record(optimization_ms=None) + "\n")
    assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record_path, 8765) == (
        "interceptor-observe",
        True,
    )

    record_path.write_text(_interceptor_record(optimization_ms=0) + "\n")
    assert ev._interceptor_arm_configuration(tmp_path, "terse", plan, record_path, 8765) == (
        "interceptor-optimize",
        True,
    )
    # An observation-only arm that actually optimized is a mismatch.
    assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record_path, 8765) == (
        "interceptor-observe",
        False,
    )

    record_path.unlink()
    assert ev._interceptor_arm_configuration(tmp_path, "terse", plan, record_path, 8765) == (
        "interceptor-optimize",
        None,
    )


def test_interceptor_stop_conditions_are_enforced() -> None:
    pilot = ev.load_pilot_config(CONFIG)
    assert (
        ev._budget_stop_reason([], pilot, elapsed_s=0, scheduled=pilot.max_trials)
        == f"trial budget reached ({pilot.max_trials})"
    )
    incomplete = ev.RunRecord(
        task_id="investigate-failure",
        arm="terse",
        trial=0,
        correct=False,
        total_tokens=None,
        coverage_events=0,
        missing_events=1,
        tool_calls=0,
        wall_s=0.1,
        usage_complete=False,
    )
    assert ev._rule_stop_reason([incomplete], pilot) == "accounting unavailable"


def test_token_semantics_registry_is_version_specific() -> None:
    assert ev.token_semantics_doc("opencode v2.4.5") is not None
    assert ev.token_semantics_doc("opencode v2.5.1") is not None
    assert ev.token_semantics_doc("opencode v9.9.9") is None
    assert ev.token_semantics_doc("") is None


# -- V01: verified harness surface -------------------------------------------


def _plan() -> ev.InterceptorPlan:
    return ev.InterceptorPlan(
        upstream_url="https://upstream.test/v1/chat/completions",
        provider_id="opencode",
        model_id="subq-savant-1.4-free",
    )


def test_interceptor_config_uses_the_verified_chat_completions_surface(tmp_path: Path) -> None:
    plan = _plan()
    ev._write_interceptor_config(tmp_path, plan, 8765)
    config = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    provider = config["providers"]["opencode"]
    assert provider["settings"]["baseURL"] == "http://127.0.0.1:8765/v1"
    assert (
        provider["models"]["subq-savant-1.4-free"]["package"]
        == "@opencode/ai/providers/openai-compatible"
    )
    server = config["mcp"]["servers"]["terse"]
    assert server["type"] == "local"
    assert server["codemode"] is False
    assert server["cwd"] == "."
    assert "mcp" in server["command"]
    assert "--workspace" in server["command"]
    assert "plugin" not in config


def test_interceptor_arm_configuration_rejects_an_unverified_surface(tmp_path: Path) -> None:
    plan = _plan()
    record = tmp_path / "records.jsonl"
    record.write_text(_interceptor_record() + "\n", encoding="utf-8")
    ev._write_interceptor_config(tmp_path, plan, 8765)
    assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record, 8765) == (
        "interceptor-observe",
        True,
    )
    # A different effective port is a different endpoint.
    assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record, 9999) == (
        "interceptor-observe",
        False,
    )

    def rewrite(mutate: object) -> None:
        config = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
        assert callable(mutate)
        mutate(config)
        (tmp_path / "opencode.json").write_text(json.dumps(config), encoding="utf-8")

    def drop_package(config: dict[str, object]) -> None:
        providers = config["providers"]
        assert isinstance(providers, dict)
        del providers["opencode"]["models"]

    def add_plugin(config: dict[str, object]) -> None:
        config["plugin"] = ["./independent-tool-plugin"]

    def add_foreign_mcp(config: dict[str, object]) -> None:
        config["mcp"]["servers"]["other"] = {"type": "local", "command": ["other"]}

    for mutate in (drop_package, add_plugin, add_foreign_mcp):
        ev._write_interceptor_config(tmp_path, plan, 8765)
        rewrite(mutate)
        assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record, 8765) == (
            "interceptor-observe",
            False,
        )
    ev._write_interceptor_config(tmp_path, plan, 8765)
    (tmp_path / ".opencode" / "plugins").mkdir(parents=True)
    assert ev._interceptor_arm_configuration(tmp_path, "native", plan, record, 8765) == (
        "interceptor-observe",
        False,
    )


# -- V02: interceptor accounting gates ---------------------------------------


def _run_record(**overrides: object) -> ev.RunRecord:
    values: dict[str, object] = {
        "task_id": "investigate-failure",
        "arm": "terse",
        "trial": 0,
        "correct": True,
        "total_tokens": 57,
        "coverage_events": 1,
        "missing_events": 0,
        "tool_calls": 1,
        "wall_s": 0.1,
        "usage_complete": True,
        "usage_state": "measured",
        "arm_config": "interceptor-optimize",
        "arm_config_verified": True,
        "interceptor_record_file_present": True,
        "interceptor_requests": 1,
        "interceptor_provider_total": 57,
        "interceptor_record_finalized": True,
        "interceptor_total_ms": 7,
        "interceptor_latency_records": 1,
    }
    values.update(overrides)
    return ev.RunRecord(**values)


def test_interceptor_gates_detect_each_missing_requirement() -> None:
    assert ev._interceptor_gate_reason(_run_record()) == ""
    cases = {
        "interceptor records missing": {"interceptor_record_file_present": False},
        "malformed interceptor records": {"interceptor_malformed_records": 1},
        "interceptor records not finalized": {"interceptor_record_finalized": False},
        "interceptor record provenance violated": {"interceptor_provenance_violations": 1},
        "incomplete request attribution": {"interceptor_unattributed_requests": 1},
        "duplicate request ids": {"interceptor_duplicate_request_ids": 1},
        "contradictory provider usage": {"interceptor_provider_contradicted": 1},
        "malformed provider usage": {"interceptor_provider_malformed": 1},
        "provider usage missing": {"interceptor_provider_missing": 1},
        "interceptor arm configuration unknown": {"arm_config_verified": None},
    }
    for expected, overrides in cases.items():
        assert ev._interceptor_gate_reason(_run_record(**overrides)) == expected


def test_interceptor_gates_stop_only_the_interceptor_experiment() -> None:
    pilot = ev.load_pilot_config(CONFIG)
    broken = _run_record(interceptor_provider_missing=1)
    assert ev._rule_stop_reason([broken], pilot) == "provider usage missing"
    # Harness-reported usage is preserved separately and never rewritten.
    assert broken.total_tokens == 57
    assert ev._interceptor_accounting_predicate([broken], pilot) is False
    assert ev._interceptor_accounting_predicate([_run_record()], pilot) is True
    # The legacy pilot has no interceptor gate and its acceptance is unchanged.
    legacy = ev.load_pilot_config(REPO / "benchmarks" / "pilot.toml")
    assert ev._interceptor_accounting_predicate([broken], legacy) is None
    assert "interceptor" not in ev._rule_stop_reason([broken], legacy)


# -- V03: matched effectiveness ---------------------------------------------


def _measured(
    arm: str,
    task: str,
    trial: int,
    provider_total: int | None,
    *,
    correct: bool = True,
    missing: int = 0,
    optimization_ms: int = 0,
    evidence: tuple[tuple[str, str], ...] = (),
) -> ev.RunRecord:
    return ev.RunRecord(
        task_id=task,
        arm=arm,
        trial=trial,
        correct=correct,
        total_tokens=999,  # harness estimate: must never feed the interceptor metric
        coverage_events=1,
        missing_events=0,
        tool_calls=1,
        wall_s=0.1,
        usage_complete=True,
        arm_config=("interceptor-optimize" if arm == "terse" else "interceptor-observe"),
        arm_config_verified=True,
        interceptor_record_file_present=True,
        interceptor_requests=1,
        interceptor_provider_total=provider_total,
        interceptor_provider_missing=missing,
        interceptor_optimization_ms=optimization_ms,
        interceptor_stream_outcomes={"complete": 1},
        interceptor_total_ms=10,
        interceptor_latency_records=1,
        optimization_evidence=evidence,
    )


def test_interceptor_effectiveness_reports_both_arms_from_provider_totals() -> None:
    plan = _plan()
    records = []
    for task in ("investigate-failure", "recover-evidence"):
        for trial in range(3):
            records.append(
                _measured(
                    "native",
                    task,
                    trial,
                    100,
                    evidence=(("recovery_invoked", "unknown"),),
                )
            )
            records.append(
                _measured(
                    "terse",
                    task,
                    trial,
                    80,
                    optimization_ms=2,
                    evidence=(("recovery_invoked", "unknown"),),
                )
            )
    # One workload with missing treatment usage can never enter the comparison.
    records.append(_measured("native", "explore-components", 0, 50))
    records.append(_measured("terse", "explore-components", 0, None, missing=1))

    effectiveness = ev._interceptor_effectiveness(records, plan, seed=7)
    observe = effectiveness["arms"]["interceptor-observe"]
    optimize = effectiveness["arms"]["interceptor-optimize"]
    assert observe["provider_reported_total_observed"] == 650
    assert optimize["provider_reported_total_observed"] is None  # one run incomplete
    assert observe["accepted_tasks"] == 7
    assert effectiveness["per_workload"]["investigate-failure"]["comparison"]["state"] == "valid"
    assert effectiveness["per_workload"]["explore-components"]["comparison"]["state"] == (
        "incomplete"
    )
    assert effectiveness["matched_comparison"]["valid_workloads"] == [
        "investigate-failure",
        "recover-evidence",
    ]
    assert effectiveness["matched_comparison"]["descriptive_raw_tokens"]["delta"] == 120
    assert (
        round(effectiveness["matched_comparison"]["primary_metric"]["relative_reduction"], 6) == 0.2
    )
    # An incomplete pair blocks the interval rather than yielding a favorable one.
    assert effectiveness["matched_comparison"]["primary_metric"]["paired_bootstrap_ci95"] is None
    assert effectiveness["matched_comparison"]["primary_metric"]["label"].startswith("incomplete")
    complete = [r for r in records if r.task_id != "explore-components"]
    ci = ev._interceptor_effectiveness(complete, plan, seed=7)["matched_comparison"][
        "primary_metric"
    ]["paired_bootstrap_ci95"]
    assert ci is not None and ci[0] > 0
    assert effectiveness["substitutions"] == {
        "byte_reduction_used": False,
        "harness_estimates_used": False,
    }
    assert optimize["recovery_activity"] == {"recovery_invoked:unknown": 6}
    assert optimize["optimization_overhead_ms"] == 12
    assert optimize["latency"]["mean_total_ms"] == 10


def test_interceptor_effectiveness_never_reports_incomplete_as_valid() -> None:
    plan = _plan()
    records = [_measured("native", "investigate-failure", 0, 100)]
    records.append(_measured("terse", "investigate-failure", 0, None, missing=1))
    effectiveness = ev._interceptor_effectiveness(records, plan, seed=1)
    assert effectiveness["matched_comparison"]["descriptive_raw_tokens"]["delta"] is None
    assert effectiveness["matched_comparison"]["primary_metric"]["paired_bootstrap_ci95"] is None
    assert effectiveness["matched_comparison"]["primary_metric"]["label"].startswith("incomplete")
    assert (
        effectiveness["per_workload"]["investigate-failure"]["arms"]["interceptor-optimize"][
            "observed_tokens_per_accepted_task"
        ]
        is None
    )

    # An unfinalized record is never aggregated into an arm total.
    unfinalized = _measured("native", "investigate-failure", 1, 100)
    unfinalized.interceptor_record_finalized = False
    integrity = ev._interceptor_effectiveness(
        [unfinalized, _measured("terse", "investigate-failure", 1, 80)], plan, seed=1
    )
    assert integrity["arms"]["interceptor-observe"]["provider_total_complete"] is False


# -- V04: evidence integrity ------------------------------------------------


def test_interceptor_records_preserve_provenance_and_finalization_problems(
    tmp_path: Path,
) -> None:
    path = tmp_path / "records.jsonl"
    path.write_text(
        "\n".join(
            [
                _interceptor_record(
                    request_id="r1",
                    provider_usage={
                        "diagnosis": "contradicted",
                        "single_count_total": None,
                        "provenance": "provider_reported_usage",
                    },
                ),
                _interceptor_record(request_id="r1", accounting_scope="task_level"),
                _interceptor_record(request_id=None),
                "{malformed",
            ]
        ),
        encoding="utf-8",
    )
    measurement = ev._read_interceptor_records(path)
    assert measurement.record_file_present is True
    assert measurement.requests == 3
    assert measurement.finalized is False
    assert measurement.duplicate_request_ids == 1
    assert measurement.unattributed_requests == 1
    assert measurement.provenance_violations == 1
    assert measurement.provider_contradicted == 1
    assert measurement.provider_missing == 2
    assert measurement.malformed_records == 1
    assert measurement.accounting_problems
    sanitized = json.dumps(measurement.sanitized_records)
    for forbidden in ('"messages"', '"content"', "authorization", "prompt"):
        assert forbidden not in sanitized


def test_interceptor_evidence_is_run_attributed_and_sanitized(tmp_path: Path) -> None:
    records = tmp_path / "records.jsonl"
    records.write_text(
        _interceptor_record(
            provider_usage={
                "diagnosis": "unverified_semantics",
                "single_count_total": 12,
                "input_tokens": 10,
                "output_tokens": 2,
                "provenance": "provider_reported_usage",
            },
            stream_outcome="incomplete",
            error="incomplete_stream",
        )
        + "\n",
        encoding="utf-8",
    )
    measurement = ev._read_interceptor_records(records)
    destination = tmp_path / "artifacts" / "pilot.json.interceptor.jsonl"
    ev._persist_interceptor_evidence(
        destination,
        run_id="investigate-failure-terse-0",
        task_id="investigate-failure",
        arm="terse",
        trial=0,
        arm_config="interceptor-optimize",
        arm_config_verified=True,
        measurement=measurement,
    )
    entry = json.loads(destination.read_text(encoding="utf-8").splitlines()[0])
    assert entry["run_id"] == "investigate-failure-terse-0"
    assert entry["task_id"] == "investigate-failure"
    assert entry["arm"] == "terse"
    assert entry["trial"] == 0
    assert entry["scope"] == ev.INTERCEPTOR_ACCOUNTING_SCOPE
    assert entry["verified_task_level_consumption"] is False
    assert entry["record_sha256"] == measurement.record_sha256
    assert entry["records"][0]["stream_outcome"] == "incomplete"
    assert entry["records"][0]["error"] == "incomplete_stream"
    assert entry["records"][0]["provider_usage"]["single_count_total"] == 12
    text = destination.read_text(encoding="utf-8")
    for forbidden in ('"messages"', '"content"', "authorization", "prompt", '"tool_calls"'):
        assert forbidden not in text


def test_run_live_keeps_records_outside_the_workspace(tmp_path: Path, monkeypatch: object) -> None:
    plan = _plan()
    launched: list[list[str]] = []

    class FakeProcess:
        stderr = None

        def __init__(self, command: list[str], **_kwargs: object) -> None:
            launched.append(command)

        def poll(self) -> int:
            return 0 if launched else 1

        def terminate(self) -> None:
            return None

        def wait(self, timeout: int | None = None) -> int:
            return 0

        def kill(self) -> None:
            return None

    evidence = tmp_path / "artifacts" / "run.interceptor.jsonl"
    captured: dict[str, object] = {}
    assert callable(monkeypatch.setattr)
    write_config = ev._write_interceptor_config

    def capture_config(workdir: Path, plan: ev.InterceptorPlan, port: int) -> None:
        write_config(workdir, plan, port)
        captured["config"] = json.loads((workdir / "opencode.json").read_text(encoding="utf-8"))

    monkeypatch.setattr(ev, "_write_interceptor_config", capture_config)
    monkeypatch.setattr(ev.subprocess, "Popen", FakeProcess)
    monkeypatch.setattr(ev, "_free_loopback_port", lambda: 18765)
    monkeypatch.setattr(ev, "_wait_loopback", lambda *_args, **_kwargs: None)
    monkeypatch.setattr(
        ev.subprocess,
        "run",
        lambda *_args, **_kwargs: subprocess.CompletedProcess([], 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(
        ev,
        "_isolation_evidence",
        lambda: {
            "facility": "bubblewrap",
            "available": True,
            "used": True,
            "validated": True,
            "signature": list(ev._sandbox_signature()),
            "guarantees": {"probe": True},
            "network": "shared",
        },
    )
    record = ev.run_live(
        ev.TASKS[0],
        "terse",
        0,
        "opencode/subq-savant-1.4-free",
        harness_version="v2.5.1",
        interceptor=plan,
        interceptor_evidence=evidence,
    )
    command = launched[0]
    assert "--record-decisions" in command
    workspace = Path(command[command.index("--workspace") + 1])
    record_path = Path(command[command.index("--record") + 1])
    assert workspace not in record_path.parents
    assert record.interceptor_record_file_present is False
    entry = json.loads(evidence.read_text(encoding="utf-8").splitlines()[0])
    assert entry["run_id"] == f"{ev.TASKS[0].task_id}-terse-0"
    assert entry["record_file_present"] is False
    config = captured["config"]
    assert isinstance(config, dict)
    assert (
        config["providers"]["opencode"]["models"]["subq-savant-1.4-free"]["package"]
        == ev.CHAT_COMPLETIONS_PACKAGE
    )


# -- V05: provider smoke acceptance -----------------------------------------


def _smoke_payload(record_path: Path, **overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "kind": ev.PROVIDER_SMOKE_KIND,
        "status": "passed",
        "provider_id": "opencode",
        "model_id": "subq-savant-1.4-free",
        "upstream_url": "https://opencode.ai/inference/openai/v1/chat/completions",
        "harness_version": "opencode v2.5.1",
        "requests": 1,
        "stream_outcomes": {"complete": 1},
        "provider_usage": "present",
        "configuration": {
            "arm": "interceptor-observe",
            "optimize": False,
            "recovery_surface": "mcp",
            "independent_tool_plugin": False,
        },
        "record_path": str(record_path),
        "record_sha256": hashlib.sha256(record_path.read_bytes()).hexdigest(),
    }
    payload.update(overrides)
    return payload


def _smoke_pilot(tmp_path: Path) -> ev.PilotConfig:
    text = CONFIG.read_text(encoding="utf-8").replace(
        "https://opencode.ai/inference/openai/v1/chat/completions",
        "https://opencode.ai/inference/openai/v1/chat/completions",
    )
    path = tmp_path / "pilot.toml"
    path.write_text(text, encoding="utf-8")
    return ev.load_pilot_config(path)


def test_provider_smoke_is_required_and_never_self_authorized(tmp_path: Path) -> None:
    pilot = _smoke_pilot(tmp_path)
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "not-run"

    smoke_path = tmp_path / pilot.interceptor.provider_smoke  # type: ignore[union-attr]
    smoke_path.parent.mkdir(parents=True)
    measured = tmp_path / "measured.jsonl"
    measured.write_text(
        _interceptor_record(
            provider_usage={"diagnosis": "unverified_semantics", "single_count_total": 12}
        )
        + "\n",
        encoding="utf-8",
    )
    smoke_path.write_text(json.dumps(_smoke_payload(measured)), encoding="utf-8")
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "passed"

    smoke_path.write_text(
        json.dumps(_smoke_payload(measured, model_id="other-model")), encoding="utf-8"
    )
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "invalid"

    # A self-declared digest that does not bind the records is rejected.
    smoke_path.write_text(
        json.dumps(_smoke_payload(measured, record_sha256="b" * 64)), encoding="utf-8"
    )
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "invalid"

    smoke_path.write_text(json.dumps(_smoke_payload(measured, status="failed")), encoding="utf-8")
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "failed"

    unmeasured = tmp_path / "unmeasured.jsonl"
    unmeasured.write_text(_interceptor_record() + "\n", encoding="utf-8")
    smoke_path.write_text(
        json.dumps(_smoke_payload(unmeasured, provider_usage="unavailable")), encoding="utf-8"
    )
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "passed-usage-unavailable"

    # Claiming usage that the records do not contain is never accepted.
    smoke_path.write_text(json.dumps(_smoke_payload(unmeasured)), encoding="utf-8")
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "invalid"

    smoke_path.write_text("{not json", encoding="utf-8")
    assert ev._provider_smoke_state(pilot, root=tmp_path).state == "invalid"


def test_readiness_separates_smoke_from_pilot_authorization(tmp_path: Path) -> None:
    pilot = _smoke_pilot(tmp_path)

    def readiness() -> dict[str, object]:
        return ev.pilot_readiness(
            pilot,
            harness_version="opencode v2.5.1",
            available_models=[pilot.model],
            opencode_available=True,
            repository_root=tmp_path,
            dry_run=True,
            isolation={
                "facility": "approved-sandbox",
                "available": True,
                "used": True,
                "validated": True,
                "basis": "approved",
            },
        )

    without_smoke = readiness()
    assert without_smoke["pilot_state"] == ev.READY_FOR_PROVIDER_SMOKE
    assert without_smoke["stages"]["provider_compatibility"]["state"] == "not-run"
    assert any(
        blocker["id"] == "provider_smoke_not_passed"
        for blocker in without_smoke["blockers"]  # type: ignore[union-attr]
    )

    smoke_path = tmp_path / pilot.interceptor.provider_smoke  # type: ignore[union-attr]
    smoke_path.parent.mkdir(parents=True)
    measured = tmp_path / "measured.jsonl"
    measured.write_text(
        _interceptor_record(
            provider_usage={"diagnosis": "unverified_semantics", "single_count_total": 12}
        )
        + "\n",
        encoding="utf-8",
    )
    smoke_path.write_text(json.dumps(_smoke_payload(measured)), encoding="utf-8")
    with_smoke = readiness()
    assert with_smoke["pilot_state"] == ev.READY_FOR_INTERCEPTOR_PILOT
    assert with_smoke["stages"]["provider_compatibility"]["state"] == "passed"


# -- V06: strict smoke acceptance -------------------------------------------


def _smoke_record(**overrides: object) -> str:
    values: dict[str, object] = {
        "request_id": "smoke-1",
        "stream": True,
        "status_code": 200,
        "stream_outcome": "complete",
        "provider_usage": {"diagnosis": "unverified_semantics", "single_count_total": 12},
    }
    values.update(overrides)
    return _interceptor_record(**values)


def test_provider_smoke_requires_one_successful_observation_only_request(
    tmp_path: Path,
) -> None:
    pilot = _smoke_pilot(tmp_path)
    smoke_path = tmp_path / pilot.interceptor.provider_smoke  # type: ignore[union-attr]
    smoke_path.parent.mkdir(parents=True)
    measured = tmp_path / "smoke.jsonl"

    def state(records: list[str], **overrides: object) -> str:
        measured.write_text("\n".join(records) + "\n", encoding="utf-8")
        smoke_path.write_text(json.dumps(_smoke_payload(measured, **overrides)), encoding="utf-8")
        return ev._provider_smoke_state(pilot, root=tmp_path).state

    assert state([_smoke_record()]) == "passed"

    # Exactly one observed request, with the payload agreeing with the records.
    assert state([_smoke_record(), _smoke_record(request_id="smoke-2")], requests=2) == "invalid"
    assert state([_smoke_record()], requests=2) == "invalid"
    # Successful HTTP status and a complete stream; no failed/interrupted request.
    assert state([_smoke_record(status_code=500)]) == "invalid"
    assert state([_smoke_record(stream_outcome="incomplete")]) == "invalid"
    # Observation-only: an optimizing smoke is not the baseline configuration.
    assert state([_smoke_record(optimized_messages=1, optimization_ms=2)]) == "invalid"
    # Explicit provider-reported usage is required.
    assert state([_smoke_record(provider_usage=None)]) == "invalid"
    # Configuration must match the pilot plan.
    assert (
        state(
            [_smoke_record()],
            configuration={
                "arm": "interceptor-optimize",
                "optimize": True,
                "recovery_surface": "mcp",
                "independent_tool_plugin": False,
            },
        )
        == "invalid"
    )
    # Declared outcomes must match the one observed record.
    assert (
        state([_smoke_record()], stream_outcomes={"complete": 1, "upstream_error": 1}) == "invalid"
    )


# -- V07: matched metric consistency ----------------------------------------


def test_matched_primary_metric_is_tokens_per_accepted_for_point_and_interval() -> None:
    plan = _plan()
    records = [
        _measured("native", "investigate-failure", 0, 100),
        _measured("terse", "investigate-failure", 0, 90),
        _measured("native", "investigate-failure", 1, 100, correct=False),
        _measured("terse", "investigate-failure", 1, 120, correct=False),
    ]
    effectiveness = ev._interceptor_effectiveness(records, plan, seed=3)
    primary = effectiveness["matched_comparison"]["primary_metric"]
    assert primary["baseline"]["tokens_per_accepted_task"] == 200
    assert primary["treatment"]["tokens_per_accepted_task"] == 210
    assert round(primary["relative_reduction"], 6) == -0.05
    descriptive = effectiveness["matched_comparison"]["descriptive_raw_tokens"]
    assert descriptive["delta"] == -10
    assert effectiveness["matched_comparison"]["scope"] == ev.INTERCEPTOR_ACCOUNTING_SCOPE
    assert effectiveness["matched_comparison"]["verified_task_level_consumption"] is False


def test_matched_interval_uses_the_same_tokens_per_accepted_objective() -> None:
    plan = _plan()
    records = []
    for trial in range(5):
        records.append(_measured("native", "investigate-failure", trial, 100))
        records.append(_measured("terse", "investigate-failure", trial, 100, correct=trial < 3))
    primary = ev._interceptor_effectiveness(records, plan, seed=5)["matched_comparison"][
        "primary_metric"
    ]
    assert primary["baseline"]["tokens_per_accepted_task"] == 100
    assert round(primary["treatment"]["tokens_per_accepted_task"], 6) == 166.666667
    assert round(primary["relative_reduction"], 6) == -0.666667
    ci = primary["paired_bootstrap_ci95"]
    assert ci is not None
    # A raw-token bootstrap would be exactly zero: both arms total 500 tokens.
    assert ci[0] < 0


def test_matched_comparison_rejects_duplicate_unmatched_and_misconfigured_identities() -> None:
    plan = _plan()
    base = []
    for trial in range(5):
        base.append(_measured("native", "investigate-failure", trial, 100))
        base.append(_measured("terse", "investigate-failure", trial, 80))

    def comparison(records: list[ev.RunRecord]) -> dict[str, object]:
        effectiveness = ev._interceptor_effectiveness(records, plan, seed=1)
        return effectiveness["matched_comparison"]  # type: ignore[no-any-return]

    duplicate = comparison([*base, _measured("native", "investigate-failure", 0, 50)])
    assert duplicate["schedule"]["rejected"]["duplicate"] == ["investigate-failure:0"]  # type: ignore[index]
    assert duplicate["primary_metric"]["paired_bootstrap_ci95"] is None  # type: ignore[index]

    unmatched = comparison(base[:-1])
    assert unmatched["schedule"]["rejected"]["unmatched"] == ["investigate-failure:4"]  # type: ignore[index]
    assert unmatched["primary_metric"]["paired_bootstrap_ci95"] is None  # type: ignore[index]

    misconfigured = [
        replace(record, arm_config_verified=False) if record.trial == 2 else record
        for record in base
    ]
    inconsistent = comparison(misconfigured)
    assert inconsistent["schedule"]["rejected"]["configuration_inconsistent"] == [  # type: ignore[index]
        "investigate-failure:2"
    ]
    assert inconsistent["primary_metric"]["paired_bootstrap_ci95"] is None  # type: ignore[index]


def test_matched_schedule_distinguishes_incomplete_plan_from_completed_sample() -> None:
    plan = _plan()
    planned = {
        (task, trial) for task in ("investigate-failure", "recover-evidence") for trial in range(3)
    }
    records = []
    for task, trial in sorted(planned):
        records.append(_measured("native", task, trial, 100))
        records.append(_measured("terse", task, trial, 80))

    complete = ev._interceptor_effectiveness(records, plan, seed=2, planned_pairs=planned)[
        "matched_comparison"
    ]
    assert complete["schedule"]["state"] == "completed_matched_sample"
    assert complete["primary_metric"]["label"] == "descriptive_matched"
    assert complete["primary_metric"]["paired_bootstrap_ci95"] is not None

    incomplete = ev._interceptor_effectiveness(records[:-2], plan, seed=2, planned_pairs=planned)[
        "matched_comparison"
    ]
    assert incomplete["schedule"]["state"] == "incomplete_planned_schedule"
    assert incomplete["schedule"]["missing_pairs"] == ["recover-evidence:2"]
    assert incomplete["primary_metric"]["label"] == "incomplete_planned_schedule"
    assert incomplete["primary_metric"]["paired_bootstrap_ci95"] is None


def test_recovery_target_uses_verifiable_post_run_evidence() -> None:
    task = next(t for t in ev.TASKS if t.task_id == "recover-evidence")
    record = _run_record(
        task_id="recover-evidence",
        arm="terse",
        optimization_evidence=(
            ("tool_output_reduction", "verified"),
            ("recovery_verified_post_run", "verified"),
        ),
    )
    # Model-issued recovery remains UNKNOWN without run-correlated telemetry,
    # but the recovery mechanism itself is verifiable by exact post-run recovery.
    assert ev._optimization_predicate([record], [task]) is True


def test_matched_arms_preserve_failed_attempt_consumption() -> None:
    plan = _plan()
    records = [
        _measured("native", "investigate-failure", 0, 100),
        _measured("terse", "investigate-failure", 0, 80, correct=False),
    ]
    effectiveness = ev._interceptor_effectiveness(records, plan, seed=1)
    arm = effectiveness["arms"]["interceptor-optimize"]
    assert arm["failed_tasks"] == 1
    assert arm["failed_task_provider_total_observed"] == 80
    assert arm["failed_task_provider_usage_missing"] == 0
    assert arm["accepted_tasks"] == 0
    assert arm["observed_tokens_per_accepted_task"] is None
    comparison = effectiveness["per_workload"]["investigate-failure"]["comparison"]
    assert comparison["state"] == "incomplete"


# -- V08: token budget consistency ------------------------------------------


def test_interceptor_token_threshold_uses_provider_consumption_only() -> None:
    pilot = ev.load_pilot_config(CONFIG)
    bounded = replace(pilot, max_total_tokens=100)
    limits = ev.pilot_limits(bounded)
    assert "between runs" in limits["enforcement"]["max_total_tokens"]
    assert "not a hard provider-side" in limits["enforcement"]["max_total_tokens"]

    # Harness-reported usage is a separate diagnostic and never drives the stop.
    harness_heavy = _run_record(total_tokens=10_000, interceptor_provider_total=20)
    assert ev._budget_stop_reason([harness_heavy], bounded, elapsed_s=0, scheduled=0) == ""

    provider_heavy = _run_record(total_tokens=1, interceptor_provider_total=100)
    assert "token threshold" in ev._budget_stop_reason(
        [provider_heavy], bounded, elapsed_s=0, scheduled=0
    )

    # The two boundaries are never added together.
    mixed = _run_record(total_tokens=90, interceptor_provider_total=20)
    assert ev._budget_stop_reason([mixed], bounded, elapsed_s=0, scheduled=0) == ""

    # Unknown consumption is not zero and stops the schedule.
    unknown = _run_record(total_tokens=1, interceptor_provider_total=None)
    assert (
        ev._budget_stop_reason([unknown], bounded, elapsed_s=0, scheduled=0)
        == "accounting unavailable"
    )

    # Legacy pilots keep using harness-reported usage.
    legacy = replace(pilot, interceptor=None, max_total_tokens=100)
    legacy_heavy = _run_record(total_tokens=100, interceptor_provider_total=None)
    assert "token threshold" in ev._budget_stop_reason(
        [legacy_heavy], legacy, elapsed_s=0, scheduled=0
    )


# -- 9router gateway profile ------------------------------------------------


def test_9router_pilot_is_a_separate_matched_profile() -> None:
    pilot = ev.load_pilot_config(REPO / "benchmarks" / "interceptor-pilot-9router.toml")
    assert pilot.interceptor is not None
    plan = pilot.interceptor
    assert pilot.model == "9router/nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b"
    assert plan.upstream_url == "http://localhost:20128/v1/chat/completions"
    assert plan.provider_env == "NINE_ROUTER_API_KEY"
    assert plan.temperature == 0.0
    assert pilot.trials == 6
    assert pilot.planned_runs() == 36
    assert plan.provider_smoke.endswith(".json")
    # The OpenCode profile is preserved unchanged.
    opencode = ev.load_pilot_config(CONFIG)
    assert opencode.model == "opencode/subq-savant-1.4-free"


def test_custom_provider_config_defines_the_sandbox_provider(tmp_path: Path) -> None:
    plan = ev.InterceptorPlan(
        upstream_url="http://localhost:20128/v1/chat/completions",
        provider_id="9router",
        model_id="ag/claude-sonnet-4-6",
        provider_env="NINE_ROUTER_API_KEY",
        temperature=0.0,
    )
    ev._write_interceptor_config(tmp_path, plan, 8765)
    config = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    provider = config["providers"]["9router"]
    # A fresh HOME in the sandbox has no global 9router definition, so the
    # project config must define the provider itself.
    assert provider["package"] == ev.CHAT_COMPLETIONS_PACKAGE
    assert provider["env"] == ["NINE_ROUTER_API_KEY"]
    assert provider["settings"]["baseURL"] == "http://127.0.0.1:8765/v1"
    assert provider["models"]["ag/claude-sonnet-4-6"]["package"] == ev.CHAT_COMPLETIONS_PACKAGE
    assert provider["models"]["ag/claude-sonnet-4-6"]["body"]["temperature"] == 0.0


def test_interceptor_config_disables_auxiliary_title_requests(tmp_path: Path) -> None:
    ev._write_interceptor_config(tmp_path, _plan(), 8765)
    config = json.loads((tmp_path / "opencode.json").read_text(encoding="utf-8"))
    # The hidden title agent issues its own model request, which would break the
    # one-request smoke contract and pollute request-boundary accounting.
    assert config["agents"]["title"]["disabled"] is True


# -- component token observability ------------------------------------------


def test_interceptor_measurement_aggregates_provider_components(tmp_path: Path) -> None:
    path = tmp_path / "records.jsonl"
    path.write_text(
        _interceptor_record(
            request_id="r1",
            provider_usage={
                "diagnosis": "unverified_semantics",
                "single_count_total": 30,
                "input_tokens": 20,
                "output_tokens": 6,
                "cached_input_tokens": 3,
                "reasoning_tokens": 1,
                "cache_write_input_tokens": 0,
            },
        )
        + "\n"
        + _interceptor_record(
            request_id="r2",
            provider_usage={
                "diagnosis": "unverified_semantics",
                "single_count_total": 12,
                "input_tokens": 8,
                "output_tokens": 2,
                "cached_input_tokens": 1,
                "reasoning_tokens": 1,
                "cache_write_input_tokens": 0,
            },
        )
        + "\n",
        encoding="utf-8",
    )
    measurement = ev._read_interceptor_records(path)
    assert measurement.input_tokens == 28
    assert measurement.output_tokens == 8
    assert measurement.cached_input_tokens == 4
    assert measurement.reasoning_tokens == 2
    assert measurement.provider_total == 42


def test_interceptor_arm_summary_separates_prompt_tokens_per_request() -> None:
    run = _measured("terse", "investigate-failure", 0, 100)
    run.interceptor_requests = 2
    run.interceptor_input_tokens = 80
    run.interceptor_output_tokens = 20
    run.interceptor_cached_input_tokens = 30
    run.interceptor_reasoning_tokens = 5
    summary = ev._interceptor_arm_summary([run])
    assert summary["provider_component_totals"] == {
        "input_tokens": 80,
        "output_tokens": 20,
        "cached_input_tokens": 30,
        "reasoning_tokens": 5,
        "cache_write_input_tokens": 0,
    }
    # Prompt-side endpoint, kept separate from the provider total.
    assert summary["observed_input_tokens_per_request"] == 40
    assert summary["observed_tokens_per_accepted_task"] == 100


def test_compiler_microbench_measures_reduction_and_recovery() -> None:
    result = ev.compiler_microbench()
    assert result["scope"] == ev.INTERCEPTOR_ACCOUNTING_SCOPE
    assert result["verified_task_level_consumption"] is False
    for task_id in ("investigate-failure", "recover-evidence", "verbose-test-fix"):
        task = result["tasks"][task_id]
        assert task["action"] == "transform"
        assert task["reduced_bytes"] < task["original_bytes"]
        assert task["reduced_token_estimate"] < task["original_token_estimate"]
        assert task["recovery_verified"] is True
    assert result["tasks"]["recover-evidence"]["query_evidence_preserved"] is True
    multi = result["tasks"]["multi-file-refactor"]
    assert multi["action"] == "epoch_compaction"
    assert multi["compacted_slots"] >= 2
    assert multi["integrity_ok"] is True
    assert multi["recovery_verified"] is True
    assert multi["reduced_bytes"] < multi["original_bytes"]


def test_run_correlated_recovery_invoked_evidence(tmp_path: Path) -> None:
    from terse.application import TerseService

    svc = TerseService(tmp_path, snapshot_blobs=True, record_decisions=True, eval_run_id="run-a")
    reply = svc.filter_tool_output(
        {
            "tool": "bash",
            "command": "pytest -v",
            "output": (
                "============================= test session starts ==============================\n"
                + ("test_a.py::test_ok PASSED\n" * 60)
                + "FAILED test_a.py::test_bad - assert 1 == 2\n"
                + "======================== 1 failed, 60 passed in 0.10s ========================\n"
            ),
            "status": "failure",
            "exit_code": 1,
            "snapshot_original": True,
        }
    )
    assert reply["action"] == "transform"
    ref = str(reply["recover_ref"])

    # Before any model recovery for run-a, run_id telemetry reports not_invoked
    ev_before = dict(ev._optimization_evidence("terse", "", tmp_path, run_id="run-a"))
    assert ev_before["recovery_invoked"] == "not_invoked"

    # When recovery is called under run-a, it becomes verified
    rec = svc.recover(ref, pattern="test_ok", context_lines=0)
    assert rec.status == "ok"
    ev_after = dict(ev._optimization_evidence("terse", "", tmp_path, run_id="run-a"))
    assert ev_after["recovery_invoked"] == "verified"

    # Without run_id (legacy call), telemetry still distinguishes unknown if no match
    ev_other = dict(ev._optimization_evidence("terse", "", tmp_path, run_id="run-other"))
    assert ev_other["recovery_invoked"] == "not_invoked"


def test_two_request_semantics_smoke_is_accepted(tmp_path: Path) -> None:
    record_path = tmp_path / "smoke2.jsonl"
    rec1 = {
        "request_id": "req-1",
        "attempt_id": "1",
        "stream": False,
        "status_code": 200,
        "optimized_messages": 0,
        "bypassed_messages": 0,
        "optimization_ms": None,
        "stream_outcome": "complete",
        "error": None,
        "accounting_scope": ev.INTERCEPTOR_ACCOUNTING_SCOPE,
        "verified_task_level_consumption": False,
        "provider_usage": {
            "input_tokens": 2000,
            "output_tokens": 10,
            "total_tokens": 2010,
            "cached_input_tokens": 0,
            "reasoning_tokens": 5,
            "diagnosis": "unverified_semantics",
            "single_count_total": 2010,
            "total_provenance": "provider_supplied",
        },
    }
    rec2 = {
        **rec1,
        "request_id": "req-2",
        "provider_usage": {
            **rec1["provider_usage"],  # type: ignore[dict-item]
            "cached_input_tokens": 1800,
        },
    }
    raw_lines = json.dumps(rec1) + "\n" + json.dumps(rec2) + "\n"
    record_path.write_text(raw_lines, encoding="utf-8")
    import hashlib

    smoke_path = tmp_path / "smoke.json"
    smoke_payload = {
        "kind": ev.PROVIDER_SMOKE_KIND,
        "smoke_mode": "two_request_semantics",
        "status": "passed",
        "provider_id": "opencode",
        "model_id": "subq-savant-1.4-free",
        "upstream_url": "https://opencode.ai/inference/openai/v1/chat/completions",
        "harness_version": "opencode v2.5.1",
        "requests": 2,
        "stream_outcomes": {"complete": 2},
        "provider_usage": "present",
        "configuration": {
            "arm": "interceptor-observe",
            "optimize": False,
            "recovery_surface": "mcp",
            "independent_tool_plugin": False,
        },
        "record_path": str(record_path),
        "record_sha256": hashlib.sha256(raw_lines.encode("utf-8")).hexdigest(),
    }
    smoke_path.write_text(json.dumps(smoke_payload), encoding="utf-8")
    eff_toml = tmp_path / "efficiency-pilot.toml"
    eff_text = CONFIG.read_text(encoding="utf-8").replace(
        '  "explore-components",   # small outputs: correct observation-only bypass\n'
        '  "investigate-failure",  # tool-output reduction\n'
        '  "recover-evidence",     # tool-output reduction + recovery\n',
        '  "explore-components",\n  "verbose-test-fix",\n  "multi-file-refactor",\n',
    )
    eff_toml.write_text(eff_text, encoding="utf-8")
    pilot = ev.load_pilot_config(eff_toml)
    assert pilot.tasks == ("explore-components", "verbose-test-fix", "multi-file-refactor")
    # Rebind smoke path to temp file for validation check
    from dataclasses import replace

    assert pilot.interceptor is not None
    pilot2 = replace(pilot, interceptor=replace(pilot.interceptor, provider_smoke=str(smoke_path)))
    smoke_state = ev._provider_smoke_state(pilot2, root=tmp_path)
    assert smoke_state.state == "passed"


def test_v2_efficiency_fixtures_build_and_golden_pass(tmp_path: Path) -> None:
    import subprocess
    import sys

    for task in ev.V2_EFFICIENCY_TASKS:
        work = tmp_path / task.task_id
        work.mkdir()
        task.build(work)
        test_target = (
            "tests/test_calc_engine.py"
            if task.task_id == "verbose-test-fix"
            else "tests/test_app.py"
        )
        before = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test_target],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        assert before.returncode != 0
        task.golden(work)
        after = subprocess.run(
            [sys.executable, "-m", "pytest", "-q", test_target],
            cwd=work,
            capture_output=True,
            text=True,
            check=False,
        )
        assert after.returncode == 0, after.stdout + after.stderr
