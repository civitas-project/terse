"""E01-E04: executable pilot, fair baseline, mechanism evidence, measurement.

Independent expectations: the pilot configuration is validated and enforced
(not merely documented); both arms get the same objective with Terse available
only as the treatment; mechanism evidence names the event it actually proved;
and usage/configuration states are never promoted from a valid-looking stream
or an arm label.
"""

from __future__ import annotations

import dataclasses
import hashlib
import importlib.util
import json
import sys
from pathlib import Path

import pytest

from terse.application import TerseService
from terse.storage import WorkspaceStore

REPO = Path(__file__).resolve().parent.parent
PILOT = REPO / "benchmarks" / "pilot.toml"

_spec = importlib.util.spec_from_file_location(
    "eval_paired_e01_e04", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def pilot_text() -> str:
    return PILOT.read_text(encoding="utf-8")


def write_pilot(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "pilot.toml"
    path.write_text(text, encoding="utf-8")
    return path


def record(
    task_id: str,
    arm: str,
    trial: int = 0,
    *,
    tokens: int | None = 1000,
    usage_complete: bool = True,
    token_semantics_verified: bool | None = True,
    arm_config: str | None = None,
    arm_config_verified: bool | None = True,
    instrumentation_s: float = 0.0,
) -> ev.RunRecord:
    return ev.RunRecord(
        task_id=task_id,
        arm=arm,
        trial=trial,
        correct=True,
        total_tokens=tokens,
        coverage_events=1 if tokens is not None else 0,
        missing_events=0 if usage_complete else 1,
        tool_calls=1,
        wall_s=1.0,
        env_fingerprint="fp",
        fixture_hash=task_id,
        usage_complete=usage_complete and tokens is not None,
        token_semantics_verified=token_semantics_verified,
        arm_config=arm_config
        if arm_config is not None
        else ("terse-plugin" if arm == "terse" else "baseline"),
        arm_config_verified=arm_config_verified,
        isolated=None,
        oracle_intact=True,
        optimization_evidence=((("tool_output_reduction", "verified"),) if arm == "terse" else ()),
        instrumentation_s=instrumentation_s,
    )


# -- E01: executable pilot configuration -------------------------------------


def test_e01_pilot_config_is_authoritative_and_scheduled() -> None:
    cfg = ev.load_pilot_config(PILOT)
    assert cfg.harness == "opencode"
    assert cfg.harness_version == "v2.4.5"
    assert cfg.model == "opencode/subq-savant-1.4-free"
    assert cfg.trials == 3
    assert cfg.seed == 20261208
    assert set(cfg.tasks) == {
        "explore-components",
        "investigate-failure",
        "recover-evidence",
        "compile-context",
    }
    assert len(cfg.planned_pairs()) == len(cfg.tasks) * cfg.trials
    assert cfg.planned_runs() == 2 * len(cfg.planned_pairs())
    assert cfg.out.endswith(".json")
    assert cfg.scope == "pilot"


def test_e01_config_rejects_unknown_task(tmp_path: Path) -> None:
    bad = pilot_text().replace(
        '  "compile-context",      # context compilation\n',
        '  "compile-context",      # context compilation\n  "ghost-task",\n',
    )
    with pytest.raises(ev.PilotConfigError, match="unknown task"):
        ev.load_pilot_config(write_pilot(tmp_path, bad))


def test_e01_config_rejects_invalid_trials_and_stop_rule(tmp_path: Path) -> None:
    with pytest.raises(ev.PilotConfigError, match="trials_per_task"):
        ev.load_pilot_config(
            write_pilot(
                tmp_path, pilot_text().replace("trials_per_task = 3", "trials_per_task = 0")
            )
        )
    bad_rule = pilot_text().replace(
        '  "configuration_mismatch",\n', '  "configuration_mismatch",\n  "when_it_looks_nice",\n'
    )
    with pytest.raises(ev.PilotConfigError, match="stop rule"):
        ev.load_pilot_config(write_pilot(tmp_path, bad_rule))


def test_e01_harness_version_mismatch_is_rejected() -> None:
    cfg = ev.load_pilot_config(PILOT)
    problems = ev.pilot_capability_problems(
        cfg, harness_version="v9.9.9", available_models=[cfg.model], opencode_available=True
    )
    assert any("harness version" in problem for problem in problems)
    assert (
        ev.pilot_capability_problems(
            cfg,
            harness_version="opencode v2.4.5",
            available_models=[cfg.model],
            opencode_available=True,
        )
        == []
    )


def test_e01_unavailable_model_is_rejected_without_substitution() -> None:
    cfg = ev.load_pilot_config(PILOT)
    problems = ev.pilot_capability_problems(
        cfg, harness_version="v2.4.5", available_models=["other/model"], opencode_available=True
    )
    assert any(cfg.model in problem for problem in problems)
    assert any("substitution" in problem for problem in problems)


def test_e01_resource_limits_distinguish_hard_and_soft() -> None:
    cfg = ev.load_pilot_config(PILOT)
    limits = ev.pilot_limits(cfg)
    assert limits["enforcement"]["strict_token_cap"] is False
    assert "soft" in limits["enforcement"]["max_total_tokens"].lower()
    assert "hard" in limits["enforcement"]["run_timeout_s"].lower()
    assert limits["hard"]["run_timeout_s"] == cfg.timeout_s
    assert limits["soft"]["max_total_tokens"] == cfg.max_total_tokens


def test_e01_budget_exhaustion_stops_scheduling() -> None:
    cfg = ev.load_pilot_config(PILOT)
    spent = [record("explore-components", "native", tokens=cfg.max_total_tokens)]
    assert "token" in ev._budget_stop_reason(spent, cfg, elapsed_s=0.0, scheduled=1).lower()
    assert (
        "wall"
        in ev._budget_stop_reason([], cfg, elapsed_s=cfg.max_wall_seconds + 1, scheduled=0).lower()
    )
    assert (
        "trial" in ev._budget_stop_reason([], cfg, elapsed_s=0.0, scheduled=cfg.max_trials).lower()
    )
    assert ev._budget_stop_reason([], cfg, elapsed_s=0.0, scheduled=0) == ""


def test_e01_accounting_unavailable_stops_scheduling() -> None:
    cfg = ev.load_pilot_config(PILOT)
    incomplete = record("explore-components", "native", tokens=None, usage_complete=False)
    assert ev._rule_stop_reason([incomplete], cfg) == "accounting unavailable"
    assert ev._rule_stop_reason([record("explore-components", "native")], cfg) == ""


def test_e01_interruption_persists_records_incrementally(tmp_path: Path) -> None:
    cfg = ev.load_pilot_config(PILOT)
    out = tmp_path / "pilot.json"
    calls = {"n": 0}

    def run_fn(task, arm, trial, model, **kwargs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 3:
            raise KeyboardInterrupt
        return record(task.task_id, arm, trial)

    outcome = ev._execute_schedule(
        cfg,
        [ev.TASKS[0]],
        run_fn=run_fn,
        model="m",
        env_fingerprint="fp",
        harness_version="v2.4.5",
        out_path=out,
    )
    assert outcome.interrupted is True
    records_path = tmp_path / "pilot.json.records.jsonl"
    lines = records_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2
    assert json.loads(lines[0])["task_id"] == ev.TASKS[0].task_id
    schedule = json.loads((tmp_path / "pilot.json.schedule.json").read_text(encoding="utf-8"))
    assert schedule["planned_pairs"] == [[ev.TASKS[0].task_id, trial] for trial in range(3)]


def test_e01_cli_rejects_conflicting_pilot_arguments() -> None:
    assert ev.main(["--dry-run", "--pilot", str(PILOT), "--trials", "1"]) == 2


def test_e01_dry_run_validates_the_actual_pilot_schedule(tmp_path: Path) -> None:
    cfg = ev.load_pilot_config(PILOT)
    out = tmp_path / "dry.json"
    assert ev.main(["--dry-run", "--pilot", str(PILOT), "--out", str(out)]) == 0
    report = json.loads(out.read_text(encoding="utf-8"))
    assert report["mode"] == "dry-run"
    assert report["design"]["scope"] == "pilot"
    assert len(report["schedule"]["planned_pairs"]) == len(cfg.planned_pairs())
    assert report["pilot"]["configuration"]["model"] == cfg.model
    assert report["ac14"] == "EXPERIMENTAL"


def test_e01_readiness_report_is_machine_readable() -> None:
    cfg = ev.load_pilot_config(PILOT)
    blocked = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation={"available": True, "used": False, "validated": False},
    )
    # A validated config and a passed dry run are not a verified execution
    # environment: unvalidated isolation stays blocked.
    assert blocked["readiness"] == "blocked"
    assert blocked["pilot_state"] == "BLOCKED_BY_ENVIRONMENT"
    assert blocked["stages"]["execution_environment"]["state"] == "unverified"

    report = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation=_verified_isolation(),
    )
    assert report["kind"] == "terse-pilot-readiness"
    assert report["readiness"] == "ready-not-authorized"
    assert report["qualification"]["ac14"] == "EXPERIMENTAL"
    assert report["capabilities"]["harness"]["state"] == "verified"
    assert report["capabilities"]["model"]["state"] == "listed"
    assert report["capabilities"]["model"]["substitution_allowed"] is False
    assert len(report["schedule"]["planned_pairs"]) == len(cfg.planned_pairs())
    blocker_ids = {blocker["id"] for blocker in report["blockers"]}
    assert "live_evaluation_not_authorized" in blocker_ids
    assert "isolation_unvalidated" not in blocker_ids
    assert report["execution"]["authorization"] == "TERSE_LIVE_EVAL=1"
    assert report["repository"]["fingerprint"]


# -- E02: fair native baseline ------------------------------------------------


def test_e02_compile_context_does_not_require_terse_in_native_arm() -> None:
    task = next(t for t in ev.TASKS if t.task_id == "compile-context")
    native = ev.prompt_for(task, "native")
    terse = ev.prompt_for(task, "terse")
    assert "terse" not in native.lower()
    assert native == task.prompt
    assert terse.startswith(task.prompt)
    assert "terse" in terse.lower()


def test_e02_recovery_prompt_does_not_require_terse_in_native_arm() -> None:
    task = next(t for t in ev.TASKS if t.task_id == "recover-evidence")
    assert "terse" not in ev.prompt_for(task, "native").lower()
    assert "terse" in ev.prompt_for(task, "terse").lower()


def test_e02_arm_configuration_is_observed_not_labelled(tmp_path: Path) -> None:
    native = tmp_path / "native"
    native.mkdir()
    assert ev._arm_configuration(native, "native") == ("baseline", True)
    treated = tmp_path / "treated"
    treated.mkdir()
    ev.install_terse_arm(treated)
    assert ev._arm_configuration(treated, "terse") == ("terse-plugin", True)
    # A "native" arm that actually has Terse installed is a configuration
    # mismatch, not a label to be trusted.
    assert ev._arm_configuration(treated, "native") == ("terse-plugin", False)


def test_e02_pilot_scope_is_explicit_and_not_full_qualification() -> None:
    cfg = ev.load_pilot_config(PILOT)
    selected = [t for t in ev.TASKS if t.task_id in set(cfg.tasks)]
    records = ev._dry_run_records(seed=cfg.seed, tasks=selected, trials=1)
    report = ev.build_report(
        records,
        model="dry-run-synthetic",
        mode="dry-run",
        harness_version="v2.4.5",
        planned_pairs={(r.task_id, r.trial) for r in records},
        seed=cfg.seed,
        pilot=cfg,
    )
    assert report["design"]["scope"] == "pilot"
    assert "pilot" in report["design"]["qualification_scope"].lower()
    assert set(report["design"]["pilot_tasks"]) == set(cfg.tasks)


def test_e02_whole_system_and_mechanism_evidence_are_separate() -> None:
    report = ev.build_report(
        ev._dry_run_records(), model="dry-run-synthetic", mode="dry-run", harness_version="v"
    )
    experiments = report["design"]["experiments"]
    assert experiments["whole_system"]["contrast"] == "native vs native+terse"
    assert "attributable tokens" in experiments["whole_system"]["primary_metric"]
    assert experiments["mechanism_evidence"]["generalizes_to_architecture"] is False
    assert experiments["mechanism_evidence"]["per_task"]


# -- E03: meaningful mechanism evidence --------------------------------------


def _context_task(**overrides: object) -> ev.Task:
    defaults: dict[str, object] = {
        "task_id": "ctx-check",
        "family": "repository_exploration",
        "prompt": "",
        "build": lambda _root: None,
        "oracle": lambda _r, _t, _o: True,
        "golden": lambda _r: "",
        "representative": True,
        "optimization_targets": ("context_compilation",),
        "context_query": "calculate_discount",
        "context_expects": ("pkg/pricing.py",),
    }
    defaults.update(overrides)
    return ev.Task(**defaults)  # type: ignore[arg-type]


def _indexed_workspace(tmp_path: Path) -> Path:
    root = tmp_path / "ws"
    (root / "pkg").mkdir(parents=True)
    (root / "pkg" / "pricing.py").write_text(
        "def calculate_discount(price, pct):\n    return price * (1 - pct / 100)\n",
        encoding="utf-8",
    )
    (root / "pkg" / "reporting.py").write_text("def render(rows):\n    return str(rows)\n")
    TerseService(root).index()
    return root


def test_e03_context_delivery_requires_expected_items(tmp_path: Path) -> None:
    root = _indexed_workspace(tmp_path)
    store = WorkspaceStore(root)
    store.ensure_schema()
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "context_compilation",
            "items": 1,
            "sufficiency": "sufficient_for_declared_scope",
            "relpaths": ["pkg/pricing.py"],
        }
    )
    evidence = dict(
        ev._optimization_evidence("terse", "", root, tool_calls=0, task=_context_task())
    )
    assert evidence["context_compilation"] == "verified"
    assert evidence["context_delivery"] == "verified"


def test_e03_nonempty_bundle_is_not_adequate_context(tmp_path: Path) -> None:
    root = _indexed_workspace(tmp_path)
    store = WorkspaceStore(root)
    store.ensure_schema()
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "context_compilation",
            "items": 1,
            "sufficiency": "sufficient_for_declared_scope",
            "relpaths": ["pkg/reporting.py"],
        }
    )
    evidence = dict(
        ev._optimization_evidence("terse", "", root, tool_calls=0, task=_context_task())
    )
    assert evidence["context_compilation"] == "failure"
    assert evidence["context_delivery"] == "failure"


def test_e03_recovery_is_verified_by_exact_recovery_not_snapshot_existence(
    tmp_path: Path,
) -> None:
    root = tmp_path / "ws"
    root.mkdir()
    store = WorkspaceStore(root)
    store.ensure_schema()
    original = b"original tool output\n"
    digest = store.put_blob(
        original,
        ref_id="tool-output",
        relpath="<tool-output>",
        expires_at=ev.time.time() + 3600,
    )
    event = {
        "kind": "optimization",
        "mechanism": "tool_output_reduction",
        "action": "transform",
        "format": "pytest",
        "diagnostics": [],
        "recover_ref": f"blob:{digest}",
        "original_sha256": hashlib.sha256(original).hexdigest(),
    }
    store.record_usage(event)
    evidence = dict(ev._optimization_evidence("terse", "", root, tool_calls=1))
    assert evidence["tool_output_reduction"] == "verified"
    assert evidence["original_retained"] == "verified"
    assert evidence["recovery_available"] == "verified"
    assert evidence["recovery_verified_post_run"] == "verified"
    # The evaluator invoked recovery; the measured run did not.
    assert evidence["recovery_invoked"] == "unknown"

    # The blob still exists, but it is not the claimed original: existence is
    # not retention or recovery evidence.
    store.record_usage({**event, "original_sha256": "0" * 64})
    evidence = dict(ev._optimization_evidence("terse", "", root, tool_calls=1))
    assert evidence["original_retained"] == "failure"
    assert evidence["recovery_verified_post_run"] == "failure"
    assert evidence["recovery_invoked"] == "unknown"


def test_e03_recovery_is_actually_invoked(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "ws"
    root.mkdir()
    store = WorkspaceStore(root)
    store.ensure_schema()
    digest = store.put_blob(b"x", ref_id="tool-output", relpath="<tool-output>", expires_at=10**12)
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "tool_output_reduction",
            "action": "transform",
            "format": "pytest",
            "diagnostics": [],
            "recover_ref": f"blob:{digest}",
            "original_sha256": hashlib.sha256(b"x").hexdigest(),
        }
    )
    calls: list[str] = []

    def fake_recover(workspace: Path, ref: str) -> bytes | None:
        calls.append(ref)
        return b"x"

    monkeypatch.setattr(ev, "_recover_exact", fake_recover)
    ev._optimization_evidence("terse", "", root, tool_calls=1)
    assert calls == [f"blob:{digest}"]


def test_e03_instrumentation_overhead_is_accounted_separately() -> None:
    task = ev.TASKS[0]
    event = ev.UsageEvent(
        provider="opencode", request_id="r", attempt_id="a", input_tokens=10, output_tokens=2
    )
    result = ev._record_from_events(
        task,
        "native",
        0,
        events=[event],
        tool_calls=1,
        correct=True,
        wall_s=1.0,
        error="",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        token_semantics_verified=True,
        instrumentation_s=0.25,
    )
    assert result.wall_s == 1.0  # instrumentation never inflates arm time
    assert result.instrumentation_s == 0.25
    report = ev.build_report([result], model="m", mode="live", harness_version="v2.4.5")
    assert report["instrumentation"]["total_s"] == pytest.approx(0.25)


# -- Preflight: readiness, attribution and prerequisite states ----------------


def _verified_isolation() -> dict[str, object]:
    return {
        "facility": "approved-sandbox",
        "binary": "/usr/bin/approved",
        "available": True,
        "version": "1.0",
        "used": True,
        "validated": True,
        "basis": "approved for live model runs",
    }


def test_preflight_failed_dry_run_cannot_be_ready() -> None:
    cfg = ev.load_pilot_config(PILOT)
    report = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=False,
        dry_run_detail="fail: synthetic failure",
        isolation=_verified_isolation(),
    )
    assert report["readiness"] == "blocked"
    assert report["pilot_state"] == "BLOCKED_BY_MEASUREMENT"
    assert report["stages"]["dry_run"]["state"] == "failed"
    assert any(blocker["id"] == "dry_run_failed" for blocker in report["blockers"])


def test_preflight_ready_requires_verified_environment_and_dry_run() -> None:
    cfg = ev.load_pilot_config(PILOT)
    unisolated = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation={"available": True, "used": False, "validated": False},
    )
    assert unisolated["readiness"] == "blocked"
    assert unisolated["pilot_state"] == "BLOCKED_BY_ENVIRONMENT"
    assert unisolated["stages"]["execution_environment"]["state"] == "unverified"

    ready = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation=_verified_isolation(),
    )
    assert ready["readiness"] == "ready-not-authorized"
    assert ready["pilot_state"] == "READY_FOR_AUTHORIZED_PILOT"
    # Readiness is still not qualification.
    assert ready["stages"]["empirical_qualification"]["state"] == "not-qualified"
    assert ready["qualification"]["ac14"] == "EXPERIMENTAL"


def test_preflight_model_listing_is_not_request_verification() -> None:
    cfg = ev.load_pilot_config(PILOT)
    report = ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation=_verified_isolation(),
    )
    model = report["capabilities"]["model"]
    assert model["state"] == "listed"
    assert model["request_verified"] is False


def test_preflight_token_normalization_is_source_backed() -> None:
    report = ev.build_report([], model="m", mode="live", harness_version="v2.4.5")
    semantics = report["token_semantics"]
    normalization = semantics["normalization"]
    assert "cache.read" in normalization["prompt_input"]
    assert "cache.write" in normalization["prompt_input"]
    assert "reasoning" in normalization["completion_output"]
    assert "normalized" in semantics["cache_write_accounting"]
    # Context occupancy versus billed consumption is not distinguishable
    # from a step_finish event, which does not expose contextTokens.
    assert semantics["context_sizing"] == "unknown"
    assert "context_sized_prompt" in semantics["unvalidated_claims"]


def test_preflight_zero_cache_and_reasoning_are_valid_measured_usage() -> None:
    event = ev.UsageEvent(
        provider="opencode",
        request_id="r",
        attempt_id="a",
        input_tokens=10,
        output_tokens=2,
        cached_input_tokens=0,
        reasoning_tokens=0,
    )
    task = ev.TASKS[0]
    result = ev._record_from_events(
        task,
        "native",
        0,
        events=[event],
        tool_calls=1,
        correct=True,
        wall_s=1.0,
        error="",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        token_semantics_verified=None,
    )
    # Zero cached/reasoning tokens are valid measured usage and not an
    # accounting failure; they only leave the subset semantics unexercised.
    assert result.usage_state == "measured"
    assert result.total_tokens == 12
    assert result.usage_complete is True
    evidence = ev.validate_token_semantics([event], str(ev.TOKEN_SEMANTICS_DOC["version"]))
    assert evidence.violations == ()
    assert evidence.verified is False
    assert any("cache.read" in reason for reason in evidence.reasons)
    assert any("reasoning" in reason for reason in evidence.reasons)
    report = ev.build_report(
        [result],
        model="m",
        mode="live",
        harness_version=str(ev.TOKEN_SEMANTICS_DOC["version"]),
    )
    # A zero-valued subset never becomes "verified" by assumption.
    assert report["overall"]["predicates"]["token_semantics"] == "unknown"


def test_preflight_token_semantics_is_validated_across_the_sample() -> None:
    task_id = ev.TASKS[0].task_id
    version = str(ev.TOKEN_SEMANTICS_DOC["version"])
    mixed = [
        record(task_id, "native", 0, token_semantics_verified=True),
        record(task_id, "terse", 0, token_semantics_verified=None),
    ]
    # One run exercised the subsets; a zero-subset run is not required to
    # repeat it, and it does not invalidate the verified relationship.
    report = ev.build_report(mixed, model="m", mode="live", harness_version=version)
    assert report["overall"]["predicates"]["token_semantics"] == "ok"

    contradicted = [
        record(task_id, "native", 0, token_semantics_verified=True),
        record(task_id, "terse", 0, token_semantics_verified=False),
    ]
    report = ev.build_report(contradicted, model="m", mode="live", harness_version=version)
    assert report["overall"]["predicates"]["token_semantics"] == "violated"


def test_preflight_post_run_recovery_is_not_model_driven(tmp_path: Path, monkeypatch) -> None:  # type: ignore[no-untyped-def]
    root = tmp_path / "ws"
    root.mkdir()
    store = WorkspaceStore(root)
    store.ensure_schema()
    original = b"original tool output\n"
    digest = store.put_blob(
        original, ref_id="tool-output", relpath="<tool-output>", expires_at=ev.time.time() + 3600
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
    monkeypatch.setattr(ev, "_recover_exact", lambda workspace, ref: original)
    evidence = dict(ev._optimization_evidence("terse", "", root, tool_calls=1))
    # The evaluator can verify that recovery *would* work, but no run-correlated
    # telemetry shows the model invoked it: that stays UNKNOWN.
    assert evidence.get("recovery_invoked") == "unknown"
    assert evidence.get("recovery_verified_post_run") == "verified"
    assert evidence.get("recovery_available") == "verified"


def test_preflight_context_delivery_is_in_run_telemetry_not_rebuild(tmp_path: Path) -> None:
    root = _indexed_workspace(tmp_path)
    store = WorkspaceStore(root)
    store.ensure_schema()
    store.record_usage(
        {
            "kind": "optimization",
            "mechanism": "context_compilation",
            "items": 1,
            "sufficiency": "sufficient_for_declared_scope",
            "relpaths": ["pkg/pricing.py"],
        }
    )
    # After the run the workspace no longer reproduces the delivered bundle
    # (the model may edit or delete files). The in-run decision is the
    # delivery evidence; a post-run rebuild must not override it either way.
    (root / "pkg" / "pricing.py").unlink()
    evidence = dict(
        ev._optimization_evidence("terse", "", root, tool_calls=0, task=_context_task())
    )
    assert evidence.get("context_delivery") == "verified"
    assert evidence.get("context_compilation") == "verified"


def test_preflight_pilot_scope_is_never_a_qualification() -> None:
    cfg = ev.load_pilot_config(PILOT)
    report = ev.build_report([], model="m", mode="live", harness_version="v", pilot=cfg)
    assert report["ac14"] == "EXPERIMENTAL"
    assert "pilot_scope_not_qualification" in report["ac14_blockers"]


def test_preflight_mechanism_evidence_is_labelled_pilot_scope() -> None:
    cfg = ev.load_pilot_config(PILOT)
    report = ev.build_report([], model="m", mode="live", harness_version="v", pilot=cfg)
    mechanism = report["design"]["experiments"]["mechanism_evidence"]
    assert mechanism["scope"] == "pilot"
    assert "not" in mechanism["note"].lower()


# -- E04: trustworthy measurement and execution -------------------------------


def _measured_event(
    *, input_tokens: int = 100, output_tokens: int = 10, cached: int = 30, reasoning: int = 2
) -> ev.UsageEvent:
    return ev.UsageEvent(
        provider="opencode",
        request_id="r",
        attempt_id="a",
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
    )


def test_e04_token_semantics_require_versioned_documentation() -> None:
    documented = str(ev.TOKEN_SEMANTICS_DOC["version"])
    events = [_measured_event()]
    assert ev.validate_token_semantics(events, "").verified is False
    assert ev.validate_token_semantics(events, "v9.9.9").verified is False
    assert ev.validate_token_semantics(events, documented).verified is True
    # A version string plus numeric consistency is not enough: each claimed
    # subset relationship must have been exercised.
    cache_only = [_measured_event(reasoning=0)]
    evidence = ev.validate_token_semantics(cache_only, documented)
    assert evidence.verified is False
    assert any("reasoning" in reason for reason in evidence.reasons)


def test_e04_usage_states_are_preserved_distinctly() -> None:
    task = ev.TASKS[0]

    def build(events, **kwargs):  # type: ignore[no-untyped-def]
        return ev._record_from_events(
            task,
            "native",
            0,
            events=events,
            tool_calls=1,
            correct=False,
            wall_s=1.0,
            error="",
            env_fingerprint="fp",
            fixture_hash="fx",
            order_index=0,
            **kwargs,
        )

    missing = build([])
    assert missing.usage_state == "missing"
    assert missing.total_tokens is None

    unavailable = ev.UsageEvent(
        provider="opencode", request_id="r2", attempt_id="a", provenance="unavailable"
    )
    partial = build([_measured_event(), unavailable])
    assert partial.usage_state == "partial"
    assert partial.total_tokens == 110

    estimated = build(
        [
            ev.UsageEvent(
                provider="opencode",
                request_id="r3",
                attempt_id="a",
                total_tokens=7,
                provenance="estimated",
            )
        ]
    )
    assert estimated.usage_state == "estimated"
    assert estimated.usage_complete is False

    measured = build([_measured_event()], token_semantics_verified=True)
    assert measured.usage_state == "measured"
    assert measured.usage_complete is True

    unverified = build([_measured_event()], token_semantics_verified=None)
    assert unverified.usage_state == "measured"
    # Not verified is not contradicted: unexercised subsets do not make the
    # accounting incomplete (the report predicate stays unknown).
    assert unverified.usage_complete is True


def test_e04_valid_stream_alone_does_not_verify_semantics() -> None:
    line = json.dumps(
        {
            "type": "step_finish",
            "sessionID": "ses_x",
            "part": {"tokens": {"input": 10, "output": 2}},
        }
    )
    parsed = ev.parse_opencode_stream(line + "\n", "run-1")
    assert parsed.complete is True
    task = ev.TASKS[0]
    result = ev._record_from_events(
        task,
        "native",
        0,
        events=parsed.events,
        tool_calls=0,
        correct=False,
        wall_s=1.0,
        error="",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        stream_complete=parsed.complete,
        token_semantics_verified=None,
    )
    assert result.usage_state == "measured"
    assert result.usage_complete is True
    report = ev.build_report(
        [result], model="m", mode="live", harness_version=str(ev.TOKEN_SEMANTICS_DOC["version"])
    )
    # A syntactically valid stream alone never verifies the subset semantics.
    assert report["overall"]["predicates"]["token_semantics"] == "unknown"


def test_e04_configuration_equivalence_needs_observed_evidence() -> None:
    task_id = ev.TASKS[0].task_id
    labelled_only = [
        record(task_id, "native", arm_config_verified=None),
        record(task_id, "terse", arm_config_verified=None),
    ]
    report = ev.build_report(labelled_only, model="m", mode="live", harness_version="v")
    assert report["overall"]["predicates"]["configuration_equivalent"] == "unknown"

    observed = [record(task_id, "native"), record(task_id, "terse")]
    report = ev.build_report(observed, model="m", mode="live", harness_version="v")
    assert report["overall"]["predicates"]["configuration_equivalent"] == "ok"

    mismatched = [
        record(task_id, "native", arm_config_verified=False),
        record(task_id, "terse"),
    ]
    report = ev.build_report(mismatched, model="m", mode="live", harness_version="v")
    assert report["overall"]["predicates"]["configuration_equivalent"] == "violated"
    assert "configuration_mismatch" in report["ac14_blockers"]


def test_e04_isolation_evidence_is_reported_from_the_environment() -> None:
    report = ev.build_report([], model="m", mode="live", harness_version="v")
    isolation = report["runtime"]["isolation"]
    assert isolation["available"] == (ev.shutil.which("bwrap") is not None)
    assert isolation["used"] == isolation["available"]
    assert "validated" in isolation
    assert "network" in isolation
    details = {entry["predicate"]: entry for entry in report["blocker_details"]}
    assert details["security"]["state"] == "unknown"
    assert "sandbox" in details["security"]["reason"].lower()
    assert report["ac14"] == "EXPERIMENTAL"


# -- F01: readiness is enforced at execution ---------------------------------


def _all_runtime_probes() -> dict[str, bool]:
    return {name: True for name in ev.REQUIRED_RUNTIME_PROBES}


def _runtime_with(**overrides: bool | None) -> dict[str, bool | None]:
    probes: dict[str, bool | None] = dict(_all_runtime_probes())
    probes.update(overrides)
    return probes


def _ready_capabilities(monkeypatch: pytest.MonkeyPatch, cfg: ev.PilotConfig) -> None:
    monkeypatch.setenv("TERSE_LIVE_EVAL", "1")
    monkeypatch.setattr(ev, "_probe_harness_version", lambda: "opencode v2.4.5")
    monkeypatch.setattr(ev, "_available_models", lambda: [cfg.model])
    monkeypatch.setattr(ev, "_isolation_evidence", _verified_isolation)
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence(_all_runtime_probes(), signature=signature),
    )


def _unvalidated_isolation() -> dict[str, object]:
    return {
        "facility": "bubblewrap",
        "binary": "/usr/bin/bwrap",
        "available": True,
        "version": "bubblewrap 0.13.1",
        "used": False,
        "validated": False,
        "basis": "available but not validated for live model runs",
    }


def _forbid_runner(monkeypatch: pytest.MonkeyPatch) -> None:
    def forbidden(*_args: object, **_kwargs: object) -> ev.RunRecord:
        raise AssertionError("model runner was invoked")

    monkeypatch.setattr(ev, "run_live", forbidden)


def test_f01_unvalidated_isolation_refuses_live_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.setattr(ev, "_isolation_evidence", _unvalidated_isolation)
    _forbid_runner(monkeypatch)
    assert ev.main(["--pilot", str(PILOT)]) == 2


def test_f01_failed_offline_validation_refuses_live_execution(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)

    def broken(*_args: object, **_kwargs: object) -> list[ev.RunRecord]:
        raise RuntimeError("broken fixture")

    monkeypatch.setattr(ev, "_dry_run_records", broken)
    _forbid_runner(monkeypatch)
    assert ev.main(["--pilot", str(PILOT)]) == 2


def test_f01_authorization_is_required_independently_of_readiness(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.delenv("TERSE_LIVE_EVAL", raising=False)
    _forbid_runner(monkeypatch)
    assert ev.main(["--pilot", str(PILOT)]) == 2


def test_f01_adhoc_live_path_is_gated_too(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.setattr(ev, "_isolation_evidence", _unvalidated_isolation)
    _forbid_runner(monkeypatch)
    assert ev.main(["--model", cfg.model, "--tasks", ev.TASKS[0].task_id]) == 2


def test_f01_pilot_live_path_rejects_runtime_failure(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence(
            _runtime_with(bridge_operation=False), signature=signature
        ),
    )
    _forbid_runner(monkeypatch)
    assert ev.main(["--pilot", str(PILOT)]) == 2


def test_f01_adhoc_live_path_requires_runtime_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence(_runtime_with(tool_filter=False), signature=signature),
    )
    _forbid_runner(monkeypatch)
    assert ev.main(["--model", cfg.model, "--tasks", ev.TASKS[0].task_id]) == 2


def test_f01_adhoc_live_path_rejects_skipped_runtime_probe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence(_runtime_with(recovery=None), signature=signature),
    )
    _forbid_runner(monkeypatch)
    assert ev.main(["--model", cfg.model, "--tasks", ev.TASKS[0].task_id]) == 2


def test_f01_adhoc_live_path_rejects_stale_runtime_evidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)

    requested: list[tuple[str, ...]] = []

    def cached(signature: tuple[str, ...]) -> ev.RuntimeEvidence:
        requested.append(signature)
        return ev.RuntimeEvidence(
            _all_runtime_probes(),
            signature=("previous-execution-configuration",),
        )

    monkeypatch.setattr(ev, "_cached_runtime_validation", cached)
    _forbid_runner(monkeypatch)
    assert ev.main(["--model", cfg.model, "--tasks", ev.TASKS[0].task_id]) == 2
    assert requested == [ev._sandbox_signature()]


def test_f01_ready_environment_reaches_the_schedule(monkeypatch: pytest.MonkeyPatch) -> None:
    cfg = ev.load_pilot_config(PILOT)
    _ready_capabilities(monkeypatch, cfg)
    scheduled: list[object] = []

    def fake_schedule(*args: object, **kwargs: object) -> ev.ScheduleOutcome:
        scheduled.append((args, kwargs))
        return ev.ScheduleOutcome()

    monkeypatch.setattr(ev, "_execute_schedule", fake_schedule)
    emitted: list[dict[str, object]] = []
    monkeypatch.setattr(ev, "_emit", lambda payload, out: emitted.append(payload))
    assert ev.main(["--pilot", str(PILOT)]) == 0
    assert len(scheduled) == 1
    assert emitted and emitted[0]["mode"] == "live"


# -- F02: stop rules and aggregate qualification share one policy ------------


def test_f02_unexercised_semantics_do_not_stop_a_bounded_pilot() -> None:
    cfg = ev.load_pilot_config(PILOT)
    unexercised = record(ev.TASKS[0].task_id, "native", token_semantics_verified=None)
    assert ev._rule_stop_reason([unexercised], cfg) == ""


def test_f02_unexercised_semantics_stop_outside_the_bounded_pilot() -> None:
    cfg = dataclasses.replace(ev.load_pilot_config(PILOT), scope="full")
    unexercised = record(ev.TASKS[0].task_id, "native", token_semantics_verified=None)
    assert "token semantics" in ev._rule_stop_reason([unexercised], cfg).lower()


def test_f02_contradicted_semantics_stop_the_pilot() -> None:
    cfg = ev.load_pilot_config(PILOT)
    contradicted = record(ev.TASKS[0].task_id, "native", token_semantics_verified=False)
    assert "contradict" in ev._rule_stop_reason([contradicted], cfg).lower()


def test_f02_missing_usage_stops_before_semantics() -> None:
    cfg = ev.load_pilot_config(PILOT)
    incomplete = record(
        ev.TASKS[0].task_id,
        "native",
        tokens=None,
        usage_complete=False,
        token_semantics_verified=None,
    )
    assert ev._rule_stop_reason([incomplete], cfg) == "accounting unavailable"


def test_f02_aggregate_qualification_matches_the_stop_policy() -> None:
    cfg = ev.load_pilot_config(PILOT)
    task_id = ev.TASKS[0].task_id
    unexercised = [
        record(task_id, "native", token_semantics_verified=None),
        record(task_id, "terse", token_semantics_verified=None),
    ]
    # No stop inside the bounded pilot...
    assert ev._rule_stop_reason(unexercised, cfg) == ""
    # ...but no qualification either: unexercised is UNKNOWN, not OK.
    report = ev.build_report(
        unexercised,
        model="m",
        mode="live",
        harness_version=str(ev.TOKEN_SEMANTICS_DOC["version"]),
        pilot=cfg,
    )
    assert report["overall"]["predicates"]["token_semantics"] == "unknown"
    assert report["overall"]["coverage_complete"] is False
    assert report["overall"]["eligibility"] != "eligible"
    assert report["ac14"] == "EXPERIMENTAL"
