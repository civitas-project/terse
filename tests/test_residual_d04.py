"""D04: empirical execution and measurement integrity.

Independent expectations: interrupted output is never discarded, a partial
event stream is never reported as complete usage, token semantics are only
validated when a harness version and exercising events prove them, the two
arms differ only by the Terse plugin, and runtime capability is recorded as
evidence rather than assumed.
"""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
_spec = importlib.util.spec_from_file_location(
    "eval_paired_d04", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)


def record(
    task_id: str,
    arm: str,
    *,
    tokens: int | None = 1000,
    correct: bool = True,
    usage_complete: bool = True,
    token_semantics_verified: bool | None = True,
    arm_config: str | None = None,
    fingerprint: str = "fp",
) -> ev.RunRecord:
    return ev.RunRecord(
        task_id=task_id,
        arm=arm,
        trial=0,
        correct=correct,
        total_tokens=tokens,
        coverage_events=1 if tokens is not None else 0,
        missing_events=0 if usage_complete else 1,
        tool_calls=1,
        wall_s=1.0,
        env_fingerprint=fingerprint,
        fixture_hash=task_id,
        usage_complete=usage_complete and tokens is not None,
        token_semantics_verified=token_semantics_verified,
        arm_config=arm_config
        if arm_config is not None
        else ("terse-plugin" if arm == "terse" else "baseline"),
        arm_config_verified=True,
        isolated=None,
        oracle_intact=True,
        optimization_evidence=((("tool_output_reduction", "verified"),) if arm == "terse" else ()),
    )


def test_d04_timeout_bytes_output_is_preserved(tmp_path: Path, monkeypatch) -> None:
    line = json.dumps(
        {
            "type": "step_finish",
            "sessionID": "ses_x",
            "part": {
                "tokens": {
                    "input": 30,
                    "output": 7,
                    "reasoning": 2,
                    "cache": {"read": 5, "write": 0},
                }
            },
        }
    )
    partial = (line + "\n").encode()

    def timeout_run(*_args, **_kwargs):  # type: ignore[no-untyped-def]
        raise subprocess.TimeoutExpired(["opencode"], 1, output=partial)

    # The isolation probes use subprocess too; bind validated evidence so this
    # test exercises the timeout path rather than the sandbox probes.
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
    monkeypatch.setattr(ev.subprocess, "run", timeout_run)
    result = ev.run_live(ev.TASKS[0], "native", 0, "model", harness_version="1.2.3")
    assert result.interrupted is True
    assert result.stream_complete is False
    assert result.usage_complete is False
    # Every exclusive component is preserved: input 30 + output 7 +
    # reasoning 2 + cache.read 5 + cache.write 0.
    assert result.total_tokens == 44
    assert result.coverage_events == 1


def test_d04_partial_stream_is_distinguished_from_complete() -> None:
    line = json.dumps({"type": "step_finish", "part": {"tokens": {"input": 10, "output": 2}}})
    complete = ev.parse_opencode_stream(line + "\n", "run-1")
    assert complete.complete is True
    truncated = ev.parse_opencode_stream(line, "run-1")
    assert truncated.truncated is True
    assert truncated.complete is False
    malformed = ev.parse_opencode_stream('{"type": "step_finish"\n', "run-1")
    assert malformed.malformed_events == 1
    assert malformed.complete is False


def test_d04_partial_usage_stays_unavailable_but_is_not_zero() -> None:
    task = ev.TASKS[0]
    events = [
        ev.UsageEvent(
            provider="opencode",
            request_id="r1",
            attempt_id="run",
            input_tokens=10,
            output_tokens=5,
        )
    ]
    result = ev._record_from_events(
        task,
        "native",
        0,
        events=events,
        tool_calls=1,
        correct=False,
        wall_s=1.0,
        error="killed",
        env_fingerprint="fp",
        fixture_hash="fx",
        order_index=0,
        stream_complete=False,
    )
    assert result.total_tokens == 15
    assert result.usage_complete is False
    assert result.stream_complete is False


def test_d04_token_semantics_need_version_and_exercised_evidence() -> None:
    events = [
        ev.UsageEvent(
            provider="opencode",
            request_id="r1",
            attempt_id="run",
            input_tokens=10,
            output_tokens=5,
            cached_input_tokens=4,
            reasoning_tokens=2,
        )
    ]
    unversioned = ev.validate_token_semantics(events, "")
    assert unversioned.verified is False
    verified = ev.validate_token_semantics(events, str(ev.TOKEN_SEMANTICS_DOC["version"]))
    assert verified.verified is True
    violating = [
        ev.UsageEvent(
            provider="opencode",
            request_id="r2",
            attempt_id="run",
            input_tokens=3,
            output_tokens=1,
            cached_input_tokens=4,
        )
    ]
    assert (
        ev.validate_token_semantics(violating, str(ev.TOKEN_SEMANTICS_DOC["version"])).verified
        is False
    )


def test_d04_exclusive_components_are_not_subset_violations() -> None:
    line = json.dumps(
        {
            "type": "step_finish",
            "sessionID": "ses_x",
            "part": {
                "id": "p1",
                "tokens": {
                    "input": 3,
                    "output": 1,
                    "reasoning": 2,
                    "cache": {"read": 4, "write": 5},
                },
            },
        }
    )
    parsed = ev.parse_opencode_stream(line + "\n", "run-1")
    evidence = ev.validate_token_semantics(parsed.events, str(ev.TOKEN_SEMANTICS_DOC["version"]))
    # cache.read exceeds input and reasoning exceeds output, which is valid
    # for exclusive fields and must not be reported as a contradiction.
    assert evidence.violations == ()
    assert evidence.verified is True


def test_d04_usage_diagnosis_distinguishes_measurement_states() -> None:
    base = {
        "usage_state": "measured",
        "usage_complete": True,
        "stream_complete": True,
        "token_semantics_verified": True,
        "malformed_usage_events": 0,
    }
    assert ev._usage_diagnosis(**base) == "verified_accounting"
    assert (
        ev._usage_diagnosis(**{**base, "token_semantics_verified": False})
        == "contradicted_semantics"
    )
    assert ev._usage_diagnosis(**{**base, "malformed_usage_events": 1}) == "malformed_usage"
    assert ev._usage_diagnosis(**{**base, "usage_state": "missing"}) == "missing_usage"
    assert (
        ev._usage_diagnosis(**{**base, "token_semantics_verified": None}) == "consistent_unverified"
    )


def test_d04_unverified_token_semantics_blocks_coverage() -> None:
    records = [
        record(ev.TASKS[0].task_id, "native", token_semantics_verified=None),
        record(ev.TASKS[0].task_id, "terse", token_semantics_verified=None),
    ]
    report = ev.build_report(records, model="m", mode="live", harness_version="1.2.3")
    assert report["overall"]["coverage_complete"] is False
    assert report["overall"]["predicates"]["token_semantics"] == "unknown"
    assert "unverified_token_semantics" in report["ac14_blockers"]
    assert report["token_semantics"]["verified_against_harness"] is None


def test_d04_configuration_mismatch_is_recorded() -> None:
    task = ev.TASKS[0].task_id
    good = [record(task, "native"), record(task, "terse")]
    report = ev.build_report(good, model="m", mode="live", harness_version="1.2.3")
    assert report["overall"]["predicates"]["configuration_equivalent"] == "ok"
    bad = [record(task, "native", arm_config="terse-plugin"), record(task, "terse")]
    report = ev.build_report(bad, model="m", mode="live", harness_version="1.2.3")
    assert report["overall"]["predicates"]["configuration_equivalent"] == "violated"
    assert "configuration_mismatch" in report["ac14_blockers"]


def test_d04_runtime_capability_is_recorded_not_claimed() -> None:
    report = ev.build_report([], model="m", mode="live", harness_version="opencode unavailable")
    runtime = report["runtime"]
    assert runtime["harness_version_known"] is False
    isolation = runtime["isolation"]
    # The evidence is whatever the actual environment supports: used only when
    # the facility is available, validated only from executed probes.
    assert isolation["available"] == (ev.shutil.which("bwrap") is not None)
    assert isolation["used"] == isolation["available"]
    assert isinstance(isolation["validated"], bool)
    assert isolation["basis"]
