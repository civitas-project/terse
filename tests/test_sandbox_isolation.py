"""Bubblewrap execution isolation for the empirical pilot.

The sandbox is only claimed as validated from probes that actually run
against the available facility; availability alone is never validation.
"""

from __future__ import annotations

import importlib.util
import os
import shutil
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "eval_paired_sandbox", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)

PILOT = REPO / "benchmarks" / "pilot.toml"

REQUIRED_GUARANTEES = {
    "host_home_hidden",
    "host_tmp_private",
    "host_read_only",
    "workspace_writable",
    "credentials_allowlisted",
    "pid_isolated",
    "harness_runs",
}

MANDATORY_RUNTIME_PROBES = {
    "harness_version",
    "python_runtime",
    "terse_cli",
    "context_delivery",
    "tool_filter",
    "recovery",
    "bridge_operation",
    "arm_separation",
}


def _all_runtime_probes() -> dict[str, bool]:
    return {name: True for name in MANDATORY_RUNTIME_PROBES}


def _fake_bwrap(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev.shutil, "which", lambda name: "/usr/bin/bwrap")


# -- environment allowlist ---------------------------------------------------


def test_sandbox_env_inherits_no_host_secret(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSE_TEST_HOST_SECRET", "leak")
    env = ev._sandbox_env(home=Path("/tmp/sandbox-home"))
    assert "TERSE_TEST_HOST_SECRET" not in env
    assert env["HOME"] == "/tmp/sandbox-home"


def test_sandbox_env_passthrough_is_explicit(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("TERSE_TEST_PROVIDER_KEY", "explicit")
    env = ev._sandbox_env(home=Path("/tmp/sandbox-home"), passthrough=["TERSE_TEST_PROVIDER_KEY"])
    assert env["TERSE_TEST_PROVIDER_KEY"] == "explicit"


def test_sandbox_signature_binds_passthrough_names_without_values(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv(ev.SANDBOX_ENV_PASSTHROUGH, "TERSE_TEST_PASSTHROUGH_A")
    monkeypatch.setenv("TERSE_TEST_PASSTHROUGH_A", "secret-value-a")
    first = ev._sandbox_signature()
    assert "TERSE_TEST_PASSTHROUGH_A" in first
    assert "secret-value-a" not in first

    monkeypatch.setenv(ev.SANDBOX_ENV_PASSTHROUGH, "TERSE_TEST_PASSTHROUGH_B")
    monkeypatch.setenv("TERSE_TEST_PASSTHROUGH_B", "secret-value-b")
    second = ev._sandbox_signature()
    assert second != first
    assert "secret-value-b" not in second


# -- command construction ----------------------------------------------------


def test_sandbox_argv_binds_workspace_after_private_tmp(tmp_path: Path) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    argv = ev._sandbox_argv(
        ["/usr/bin/true"],
        workspace=workspace,
        home=home,
        bwrap="/usr/bin/bwrap",
    )
    assert argv[0] == "/usr/bin/bwrap"
    assert "--unshare-pid" in argv
    assert "--die-with-parent" in argv
    assert "--unshare-net" not in argv  # provider access is required for live runs
    assert argv.index("--tmpfs") < argv.index(str(workspace))
    bind = argv.index("--bind", argv.index("--tmpfs"))
    assert argv[bind + 1 : bind + 3] == [str(workspace), str(workspace)]
    assert str(home) in argv
    # Executable identity, not a host-specific resolved name (S02).
    assert os.path.samefile(argv[-1], "/usr/bin/true")


def test_sandbox_argv_resolves_executable_identity(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A controlled fixture where the invoked name differs from the target."""
    real = tmp_path / "tool-real"
    real.write_text("#!/bin/sh\n", encoding="utf-8")
    real.chmod(0o755)
    invoked = tmp_path / "tool"
    invoked.symlink_to(real)
    monkeypatch.setattr(ev.shutil, "which", lambda name: str(invoked) if name == "tool" else None)
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    argv = ev._sandbox_argv(["tool"], workspace=workspace, home=home, bwrap="/usr/bin/bwrap")
    # The effective executable is the resolved target, not the invoked name.
    assert argv[-1] != str(invoked)
    assert os.path.samefile(argv[-1], invoked)


# -- evidence derivation -----------------------------------------------------


def test_isolation_evidence_fails_closed_without_bwrap(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ev.shutil, "which", lambda name: None)
    evidence = ev._isolation_evidence()
    assert evidence["available"] is False
    assert evidence["used"] is False
    assert evidence["validated"] is False


def test_isolation_evidence_requires_every_probe(monkeypatch: pytest.MonkeyPatch) -> None:
    _fake_bwrap(monkeypatch)
    evidence = ev._isolation_evidence(
        probe_runner=lambda probe: probe.name != "credentials_allowlisted"
    )
    assert evidence["used"] is True
    assert evidence["validated"] is False
    guarantees = evidence["guarantees"]
    assert isinstance(guarantees, dict)
    assert guarantees["credentials_allowlisted"] is False
    assert guarantees["host_tmp_private"] is True
    # Network filtering is not available from bubblewrap alone; it is recorded
    # as a limitation, never silently dropped.
    assert str(evidence["network"]).startswith("shared")
    assert evidence["state"] == "failed"
    assert evidence["complete"] is False


def test_isolation_evidence_validated_only_when_all_probes_pass(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _fake_bwrap(monkeypatch)
    evidence = ev._isolation_evidence(probe_runner=lambda probe: True)
    assert evidence["used"] is True
    assert evidence["validated"] is True
    guarantees = evidence["guarantees"]
    assert isinstance(guarantees, dict)
    assert set(guarantees) == REQUIRED_GUARANTEES
    assert all(guarantees.values())
    assert evidence["state"] == "validated"
    assert evidence["complete"] is False  # network egress remains shared


def test_probe_specs_are_self_contained_and_cover_the_guarantees(
    tmp_path: Path,
) -> None:
    workspace = tmp_path / "workspace"
    home = tmp_path / "home"
    workspace.mkdir()
    home.mkdir()
    marker = tmp_path / "host-secret"
    marker.write_text("secret")
    specs = ev._sandbox_probe_specs(
        workspace=workspace,
        home=home,
        hidden_marker=marker,
        bwrap="/usr/bin/bwrap",
    )
    assert {spec.name for spec in specs} == REQUIRED_GUARANTEES
    for spec in specs:
        assert spec.argv[0] == "/usr/bin/bwrap"
        assert spec.argv[-2] == "-c"


# -- the runner actually uses the sandbox -------------------------------------


def _task() -> ev.Task:
    return ev.Task(
        task_id="sandbox-probe",
        family="probe",
        prompt="probe",
        build=lambda root: (root / "input.txt").write_text("hello", encoding="utf-8"),
        oracle=lambda root, text, oracle_root: True,
        golden=lambda root: "",
        representative=True,
    )


def test_run_live_refuses_unsandboxed_execution(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(ev.shutil, "which", lambda name: None)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("harness was invoked without isolation")

    monkeypatch.setattr(ev.subprocess, "run", forbidden)
    record = ev.run_live(_task(), "native", 0, "opencode/subq-savant-1.4-free")
    assert record.correct is False
    assert "isolation" in record.error.lower()
    assert record.isolated is not True


# -- S04: isolation claims are bound to effective evidence -------------------


def _validated_isolation() -> dict[str, object]:
    return {
        "facility": "bubblewrap",
        "available": True,
        "used": True,
        "validated": True,
        "signature": list(ev._sandbox_signature()),
        "guarantees": {"probe": True},
        "network": "shared",
    }


def test_cached_validation_is_keyed_by_effective_configuration(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []

    def fake_validation(runner: object = None) -> dict[str, bool]:
        calls.append(1)
        return {"probe": True}

    monkeypatch.setattr(ev, "_sandbox_validation", fake_validation)
    ev._cached_sandbox_validation.cache_clear()
    first = ev._cached_sandbox_validation(("bwrap", "/usr"))
    again = ev._cached_sandbox_validation(("bwrap", "/usr"))
    changed = ev._cached_sandbox_validation(("bwrap", "/usr", "/extra"))
    assert first == again == changed
    assert len(calls) == 2  # unchanged configuration reuses; a change revalidates


def test_run_live_marks_failed_initialization_as_not_isolated(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ev, "_isolation_evidence", _validated_isolation)
    monkeypatch.setattr(ev, "_sandbox_argv", lambda command, **kwargs: ["SANDBOX", *command])
    monkeypatch.setattr(
        ev.subprocess,
        "run",
        lambda argv, **kwargs: ev.subprocess.CompletedProcess(
            argv, 1, stdout="", stderr="bwrap: setup failed"
        ),
    )
    record = ev.run_live(_task(), "native", 0, "opencode/subq-savant-1.4-free")
    assert record.isolated is False


def test_run_live_executes_the_harness_inside_the_sandbox(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    captured: dict[str, object] = {}

    def fake_sandbox(command: list[str], **kwargs: object) -> list[str]:
        captured["command"] = command
        marker = kwargs.get("ready_marker")
        if marker is not None:
            Path(str(marker)).write_text("ok", encoding="utf-8")
        return ["SANDBOX", *command]

    def fake_run(argv: list[str], **kwargs: object) -> object:
        captured["argv"] = argv
        captured["env"] = kwargs.get("env")
        return ev.subprocess.CompletedProcess(argv, 0, stdout="", stderr="")

    monkeypatch.setattr(ev, "_isolation_evidence", _validated_isolation)
    monkeypatch.setattr(ev, "_sandbox_argv", fake_sandbox)
    monkeypatch.setattr(ev.subprocess, "run", fake_run)
    monkeypatch.setenv("TERSE_TEST_HOST_SECRET", "leak")
    record = ev.run_live(_task(), "native", 0, "opencode/subq-savant-1.4-free")
    assert captured["command"][0] == "opencode"
    assert captured["argv"][0] == "SANDBOX"
    env = captured["env"]
    assert isinstance(env, dict)
    assert "TERSE_TEST_HOST_SECRET" not in env
    assert record.isolated is True


@pytest.mark.skipif(
    shutil.which("bwrap") is None or shutil.which("opencode") is None,
    reason="bubblewrap and the opencode harness are required for the real probe",
)
def test_real_bwrap_probes_validate_this_host() -> None:
    evidence = ev._isolation_evidence()
    assert evidence["available"] is True
    assert evidence["validated"] is True, evidence


# -- S07: readiness is bound to runtime acceptance ---------------------------


def _ready_report(runtime: dict[str, bool | None]) -> dict:
    cfg = ev.load_pilot_config(PILOT)
    return ev.pilot_readiness(
        cfg,
        harness_version="opencode v2.4.5",
        available_models=[cfg.model],
        opencode_available=True,
        dry_run=True,
        isolation=_validated_isolation(),
        runtime=runtime,
    )


def test_s07_incomplete_runtime_evidence_blocks_readiness() -> None:
    report = _ready_report({"harness_version": True})
    assert report["pilot_state"] == "BLOCKED_BY_ENVIRONMENT"
    assert report["stages"]["runtime"]["state"] != "validated"
    blocker = next(b for b in report["blockers"] if b["id"] == "runtime_unvalidated")
    assert "missing" in blocker["detail"]


def test_s07_runtime_probe_failure_blocks_readiness() -> None:
    report = _ready_report({"bridge_operation": False})
    assert report["pilot_state"] == "BLOCKED_BY_ENVIRONMENT"
    assert report["stages"]["runtime"]["state"] == "failed"
    assert any(blocker["id"] == "runtime_unvalidated" for blocker in report["blockers"])


def test_s07_skipped_runtime_probe_is_never_pass() -> None:
    report = _ready_report({"bridge_operation": None})
    assert report["stages"]["runtime"]["state"] == "unknown"
    assert report["pilot_state"] == "BLOCKED_BY_ENVIRONMENT"


def test_s07_runtime_validation_cache_is_keyed_by_policy(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[int] = []
    monkeypatch.setattr(ev, "_runtime_evidence", lambda: calls.append(1) or {"probe": True})
    ev._cached_runtime_validation.cache_clear()
    ev._cached_runtime_validation(("a",))
    ev._cached_runtime_validation(("a",))
    ev._cached_runtime_validation(("b",))
    assert len(calls) == 2


def test_s07_runtime_evidence_classes_are_not_conflated() -> None:
    report = _ready_report({"bridge_operation": True, "arm_separation": True})
    classification = report["stages"]["runtime"]["classification"]
    # The offline fixture and real plugin loading are verified, but neither
    # proves that the harness invoked the bridge during a model-driven run.
    assert classification["offline_bridge_fixture"] == "verified"
    assert classification["opencode_plugin_loading"] == "verified"
    assert classification["model_driven_callback"] == "unknown"


def test_s07_unidentified_runtime_evidence_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ev, "_cached_runtime_validation", lambda signature: _all_runtime_probes())
    evidence, detail = ev._runtime_acceptance_now()
    assert "identity" in detail
    assert evidence["unidentified_runtime_evidence"] is False


def test_s07_incomplete_signed_runtime_evidence_is_rejected(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence({"harness_version": True}, signature=signature),
    )
    _, detail = ev._runtime_acceptance_now()
    assert "missing" in detail


def test_s07_runtime_evidence_is_bound_to_its_policy_signature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(ev, "_runtime_evidence", lambda: {"probe": True})
    ev._cached_runtime_validation.cache_clear()
    evidence = ev._cached_runtime_validation(("test-policy",))
    assert evidence.signature == ("test-policy",)


def test_s07_shared_network_requires_operator_acceptance(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cfg = ev.load_pilot_config(PILOT)
    monkeypatch.setenv("TERSE_LIVE_EVAL", "1")
    monkeypatch.delenv("TERSE_ACCEPT_SHARED_NETWORK", raising=False)
    monkeypatch.setattr(ev, "_probe_harness_version", lambda: "opencode v2.4.5")
    monkeypatch.setattr(ev, "_available_models", lambda: [cfg.model])
    monkeypatch.setattr(
        ev,
        "_isolation_evidence",
        lambda: {**_validated_isolation(), "network": "shared: probe"},
    )
    monkeypatch.setattr(
        ev,
        "_cached_runtime_validation",
        lambda signature: ev.RuntimeEvidence(_all_runtime_probes(), signature=signature),
    )
    monkeypatch.setattr(ev, "_execute_schedule", lambda *args, **kwargs: ev.ScheduleOutcome())
    monkeypatch.setattr(ev, "_emit", lambda payload, out: None)
    assert ev.main(["--pilot", str(PILOT)]) == 2
    monkeypatch.setenv("TERSE_ACCEPT_SHARED_NETWORK", "1")
    assert ev.main(["--pilot", str(PILOT)]) == 0


@pytest.mark.skipif(
    shutil.which("bwrap") is None
    or shutil.which("opencode") is None
    or shutil.which("bun") is None,
    reason="bubblewrap, opencode and bun are required for real runtime probes",
)
def test_s07_runtime_evidence_passes_this_host() -> None:
    results = ev._runtime_evidence()
    assert results
    assert all(value is True for value in results.values()), results


# -- S03: correctness oracles execute inside the sandbox ---------------------


def _oracle_task_root(tmp_path: Path) -> Path:
    root = tmp_path / "task"
    root.mkdir()
    (root / "impl.py").write_text("VALUE = 1\n", encoding="utf-8")
    return root


@pytest.mark.skipif(
    shutil.which("bwrap") is None, reason="bubblewrap is required for the real oracle probe"
)
def test_pytest_oracle_runs_inside_the_sandbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _oracle_task_root(tmp_path)
    oracle = tmp_path / "oracle"
    oracle.mkdir()
    marker = tmp_path / "host-marker"
    marker.write_text("host only", encoding="utf-8")
    (oracle / "test_probe.py").write_text(
        "import os, pathlib\n"
        "def test_hidden():\n"
        f"    assert not pathlib.Path({str(marker)!r}).exists()\n"
        "    assert 'TERSE_ORACLE_HOST_SECRET' not in os.environ\n"
        "def test_authoritative_read_only():\n"
        "    p = pathlib.Path(__file__)\n"
        "    try:\n"
        "        p.write_text('tampered')\n"
        "    except OSError:\n"
        "        return\n"
        "    raise AssertionError('authoritative test was writable')\n",
        encoding="utf-8",
    )
    monkeypatch.setenv("TERSE_ORACLE_HOST_SECRET", "leak")
    assert ev._run_pytest_oracle(root, "test_probe.py", oracle, ("impl.py",)) is True


def test_pytest_oracle_fails_closed_without_isolation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    root = _oracle_task_root(tmp_path)
    oracle = tmp_path / "oracle"
    oracle.mkdir()
    (oracle / "test_probe.py").write_text("def test_ok():\n    assert True\n", encoding="utf-8")
    monkeypatch.setattr(ev.shutil, "which", lambda name: None)

    def forbidden(*_args: object, **_kwargs: object) -> object:
        raise AssertionError("oracle executed without isolation")

    monkeypatch.setattr(ev.subprocess, "run", forbidden)
    assert ev._run_pytest_oracle(root, "test_probe.py", oracle, ("impl.py",)) is False
