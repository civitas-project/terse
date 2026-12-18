"""M15: prepared live evaluation for legacy vs adaptive, verified offline."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from terse.core.evaluation import UsageEvent

REPO = Path(__file__).resolve().parent.parent


def _load() -> Any:
    import sys

    spec = importlib.util.spec_from_file_location(
        "adaptive_live_eval", REPO / "benchmarks" / "adaptive_live_eval.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


EVAL = _load()


def _usage(arm: str, total_input: int = 100, outcome: str = "success", tag: str = "") -> UsageEvent:
    return UsageEvent(
        provider="opencode",
        request_id=f"r-{arm}{tag}",
        attempt_id=f"a-{arm}{tag}",
        input_tokens=total_input,
        output_tokens=20,
        cached_input_tokens=40,
        outcome=outcome,
    )


def _attempt(
    task: str, trial: int, arm: str, correct: bool, total_input: int = 100, outcome: str = "success"
) -> Any:
    return EVAL.Attempt(
        task_id=task,
        trial=trial,
        arm=arm,
        order=0,
        output="x",
        correct=correct,
        usage=_usage(arm, total_input, outcome, tag=f"-{task}-{trial}"),
    )


def test_arm_order_alternates_and_keeps_both_arms() -> None:
    first = [EVAL.arm_order(7, "task", trial) for trial in range(4)]
    assert all(set(order) == {"legacy", "adaptive"} for order in first)
    assert first[0] != first[1]
    assert first[0] == first[2]
    assert first == [EVAL.arm_order(7, "task", trial) for trial in range(4)]


def test_arm_options_only_toggle_renderer() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("."))
    legacy = config.arm_options("legacy")
    adaptive = config.arm_options("adaptive")
    assert legacy["transport"] == adaptive["transport"] == "oneshot"
    assert legacy["adaptiveRendering"] is False
    assert adaptive["adaptiveRendering"] is True
    with pytest.raises(ValueError):
        config.arm_options("both")


def _record(
    path: str = "pkg/report.py",
    symbol: str = "render_report",
    line: int | None = None,
    numbers: tuple[tuple[str, Any], ...] = (),
) -> Any:
    return EVAL.ExpectedRecord(path=path, symbol=symbol, line=line, numbers=numbers)


def _rows(*rows: Any) -> str:
    return json.dumps({"rows": list(rows)})


def _vector_task() -> Any:
    return EVAL.Task(
        task_id="vector",
        prompt="p",
        records=(
            _record(
                line=12,
                numbers=(("value", EVAL.NumberToken("1e-400", "float")),),
            ),
        ),
    )


VECTORS = [
    '{"rows":[{"path":"pkg/report.py","symbol":"render_report","line":12,"value":1e-400}]}',
    '{"rows":[{"path":"pkg/report.py","symbol":"render_report","line":12,"value":"float:1e-400"}]}',
    '{"rows":[{"path":"pkg/report.py","symbol":"other","line":12,"value":1e-400},'
    '{"path":"pkg/wrong.py","symbol":"render_report","line":12,"value":1e-400}]}',
]


def test_official_vectors_only_the_first_passes() -> None:
    results = [EVAL.check_task(_vector_task(), text)[0] for text in VECTORS]
    assert results == [True, False, False]


def test_ordinary_strings_cannot_mimic_number_tokens() -> None:
    task = _vector_task()
    base = {"path": "pkg/report.py", "symbol": "render_report", "line": 12}
    assert EVAL.check_task(task, _rows({**base, "value": "int:1e-400"}))[0] is False
    assert EVAL.check_task(task, _rows({**base, "value": True}))[0] is False
    assert EVAL.check_task(task, _rows({**base, "value": None}))[0] is False


def test_path_and_symbol_must_share_a_record() -> None:
    task = EVAL.Task(
        task_id="attribution", prompt="p", records=(_record(path="pkg/a.py", symbol="helper"),)
    )
    assert EVAL.check_task(task, _rows({"path": "pkg/a.py", "symbol": "helper"}))[0] is True
    assert EVAL.check_task(task, _rows({"path": "pkg/a.py"}, {"symbol": "helper"}))[0] is False


def test_swapped_numbers_are_not_credited_by_membership() -> None:
    task = EVAL.Task(
        task_id="swap",
        prompt="p",
        records=(
            _record(path="a.py", symbol="alpha", numbers=(("n", EVAL.NumberToken("1", "int")),)),
            _record(path="b.py", symbol="beta", numbers=(("n", EVAL.NumberToken("2", "int")),)),
        ),
    )
    swapped = _rows(
        {"path": "a.py", "symbol": "alpha", "n": 2},
        {"path": "b.py", "symbol": "beta", "n": 1},
    )
    assert EVAL.check_task(task, swapped)[0] is False


def test_duplicate_rows_cannot_satisfy_two_expectations() -> None:
    task = EVAL.Task(
        task_id="dup", prompt="p", records=(_record(path="a.py"), _record(path="a.py"))
    )
    assert EVAL.check_task(task, _rows({"path": "a.py", "symbol": "render_report"}))[0] is False
    shared = _rows(
        {"path": "a.py", "symbol": "render_report"},
        {"path": "a.py", "symbol": "render_report"},
    )
    assert EVAL.check_task(task, shared)[0] is True


@pytest.mark.parametrize(
    ("token", "category", "accepted", "rejected"),
    [
        ("-0", "int", "-0", "0"),
        ("0", "int", "0", "-0"),
        ("1.20E+003", "float", "1.20E+003", "1200"),
        ("1200", "int", "1200", "1.20E+003"),
        ("1.234567890123456789", "float", "1.234567890123456789", "1.2345678901234567"),
        ("1e400", "float", "1e400", "1e-400"),
        ("9007199254740993", "int", "9007199254740993", "9007199254740992"),
    ],
)
def test_numeric_controls_keep_exact_lexemes(
    token: str, category: str, accepted: str, rejected: str
) -> None:
    task = EVAL.Task(
        task_id="n",
        prompt="p",
        records=(_record(numbers=(("value", EVAL.NumberToken(token, category)),)),),
    )
    good = f'{{"rows":[{{"path":"pkg/report.py","symbol":"render_report","value":{accepted}}}]}}'
    bad = f'{{"rows":[{{"path":"pkg/report.py","symbol":"render_report","value":{rejected}}}]}}'
    assert EVAL.check_task(task, good)[0] is True
    assert EVAL.check_task(task, bad)[0] is False


def test_response_contract_rejects_decoys_duplicates_and_ambiguity() -> None:
    task = _vector_task()
    valid = VECTORS[0]
    assert EVAL.check_task(task, valid + ' {"rows": []}')[0] is False  # trailing decoy
    assert EVAL.check_task(task, "```json\n" + valid + "\n```")[0] is False  # fencing
    duplicate = valid.replace('"value":1e-400', '"value":1e-400,"value":1e-400')
    assert EVAL.check_task(task, duplicate)[0] is False  # duplicate decoded key
    assert EVAL.check_task(task, valid.replace("1e-400", "NaN"))[0] is False
    assert EVAL.check_task(task, valid.replace("1e-400", "Infinity"))[0] is False
    deep = '{"rows": [' + "[" * 70 + "]" * 70 + "]}"
    assert EVAL.check_task(task, deep)[0] is False
    assert EVAL.check_task(task, "x" * (EVAL.MAX_RESPONSE_CHARS + 1))[0] is False
    extra = _rows(
        {"path": "pkg/report.py", "symbol": "render_report", "line": 12, "value": 1e-400, "pad": 1}
    )
    assert EVAL.check_task(task, extra)[0] is False


def test_unknown_contract_version_is_not_graded() -> None:
    task = EVAL.Task(task_id="t", prompt="p", response_contract="rows-v0")
    assert EVAL.check_task(task, _rows({"path": "a"})) == (False, {"contract": False})


def test_summary_counts_failures_in_denominator() -> None:
    attempts = [
        _attempt("t", 0, "adaptive", True, 100),
        _attempt("t", 1, "adaptive", False, 50),
        _attempt("t", 2, "adaptive", False, 30, outcome="failure"),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["attempts"] == 3
    assert summary["accepted"] == 1
    assert summary["failed"] == 1
    assert summary["total_tokens"] == 240  # every attempt, kept
    assert summary["tokens_per_accepted"] == 240.0


def test_zero_accepted_is_undefined_never_zero() -> None:
    summary = EVAL.summarize([_attempt("t", 0, "adaptive", False)])
    assert summary["accepted"] == 0
    assert summary["tokens_per_accepted"] is None


def test_paired_analysis_reports_median_ci_and_regressions() -> None:
    attempts = []
    for trial, (legacy_in, adaptive_in) in enumerate(((100, 80), (100, 120), (100, 90))):
        attempts.append(_attempt("t", trial, "legacy", True, legacy_in))
        attempts.append(_attempt("t", trial, "adaptive", True, adaptive_in))
    report = EVAL.paired_analysis(attempts, seed=7)
    assert report["pairs"] == 3
    assert report["median_total_delta"] == -10
    assert report["adaptive_cheaper_pairs"] == 2
    assert report["regressed_pairs"] == 1
    assert report["median_total_delta_ci95"] is not None
    assert report["unmatched_or_missing"] == []


def test_dry_run_is_offline_and_detects_the_legacy_defect() -> None:
    config = EVAL.EvalConfig(model="", workspace=Path("."), trials=2, seed=7)
    report = EVAL.dry_run(config)
    assert report["live"] is False
    assert report["arms"]["legacy"]["accepted"] < report["arms"]["legacy"]["completed"]
    assert report["arms"]["adaptive"]["tokens_per_accepted"] is not None
    assert report["paired"]["pairs"] == 4
    assert "synthetic plumbing only" in report["note"]


def test_live_guard_refuses_without_authorization(capsys: Any) -> None:
    assert EVAL.live_authorized({}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1"}) is False
    assert EVAL.live_authorized({"TERSE_EVAL_MODEL": "m"}) is False
    assert EVAL.live_authorized({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m"}) is True


def test_cli_dry_run_emits_json(capsys: Any) -> None:
    assert EVAL.main(["--dry-run", "--json"]) == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["kind"] == "adaptive-live-eval"
    assert payload["config"]["transport"] == "oneshot"
    assert payload["evaluator"]["version"] == EVAL.EVALUATOR_VERSION


# -- M22: accounting, shared execution path and the guarded live route -------


def test_duplicate_streaming_snapshots_count_once() -> None:
    snapshot = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="a", input_tokens=100, output_tokens=5
    )
    larger = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="a", input_tokens=120, output_tokens=5
    )
    attempts = [
        EVAL.Attempt("t", 0, "adaptive", 0, "", True, snapshot),
        EVAL.Attempt("t", 0, "adaptive", 1, "", True, larger),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["total_tokens"] == 125
    assert summary["duplicate_usage_events_removed"] == 1


def test_retries_are_billed_once_per_attempt() -> None:
    first = EVAL.UsageEvent(
        provider="p", request_id="r", attempt_id="1", input_tokens=100, outcome="failure"
    )
    retry = EVAL.UsageEvent(provider="p", request_id="r", attempt_id="2", input_tokens=80)
    attempts = [
        EVAL.Attempt("t", 0, "adaptive", 0, "", False, first),
        EVAL.Attempt("t", 0, "adaptive", 1, "", True, retry),
    ]
    summary = EVAL.summarize(attempts)
    assert summary["total_tokens"] == 180
    assert summary["failed"] == 1


def test_missing_usage_is_never_zero_and_coverage_is_shown() -> None:
    missing = EVAL.UsageEvent(
        provider="p", request_id="r1", attempt_id="a", provenance="unavailable"
    )
    alone = EVAL.summarize([EVAL.Attempt("t", 0, "adaptive", 0, "", False, missing)])
    assert alone["total_tokens"] is None
    assert alone["missing_usage"] == 1
    assert alone["usage_coverage"] == 0.0
    known = EVAL.UsageEvent(provider="p", request_id="r2", attempt_id="a", input_tokens=10)
    partial = EVAL.summarize(
        [
            EVAL.Attempt("t", 0, "adaptive", 0, "", False, missing),
            EVAL.Attempt("t", 1, "adaptive", 1, "", True, known),
        ]
    )
    assert partial["total_tokens"] == 10
    assert partial["usage_coverage"] == 0.5


def test_zero_accepted_keeps_cost_undefined() -> None:
    summary = EVAL.summarize([_attempt("t", 0, "adaptive", False)])
    assert summary["accepted"] == 0
    assert summary["tokens_per_accepted"] is None
    assert summary["accepted_attempted"] == 0.0


def test_token_accounting_separates_bytes_estimate_and_exact() -> None:
    text = "é" * 10  # 20 UTF-8 bytes
    unavailable = EVAL.token_accounting(text)
    assert unavailable["utf8_bytes"] == 20
    assert unavailable["approx_tokens"] == 5
    assert unavailable["approx_method"] == "bytes/4-estimate"
    assert unavailable["exact_tokens"] is None
    assert unavailable["exact_provenance"] == "unavailable"
    measured = EVAL.token_accounting(text, counter=lambda value: 7, tokenizer="test-tokenizer/1")
    assert measured["exact_tokens"] == 7
    assert measured["tokenizer"] == "test-tokenizer/1"
    assert measured["exact_provenance"] == "measured"


def test_bridge_options_exact_payload_and_noop_control() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("/ws"))
    legacy = EVAL.bridge_options(config, "legacy")
    assert legacy == {
        "enabled": True,
        "snapshotOriginal": True,
        "timeoutMs": 15_000,
        "pythonCommand": sys.executable,
        "transport": "oneshot",
        "adaptiveRendering": False,
    }
    assert EVAL.bridge_options(config, "legacy") == legacy  # no-op control
    adaptive = EVAL.bridge_options(config, "adaptive")
    assert adaptive == {**legacy, "adaptiveRendering": True}


def test_execute_pairs_spy_sees_only_renderer_differ() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("/ws"), trials=2, seed=7)
    tasks = [EVAL.Task(task_id="t", prompt="same prompt")]
    seen = []

    def transport(request: Any) -> tuple[str, Any]:
        seen.append(request)
        usage = EVAL.UsageEvent(
            provider="p", request_id=f"r{len(seen)}", attempt_id="a", input_tokens=1
        )
        return '{"rows": []}', usage

    EVAL.execute_pairs(config, tasks, transport)
    assert len(seen) == 4
    for trial in (0, 1):
        pair = [request for request in seen if request.trial == trial]
        assert {request.arm for request in pair} == {"legacy", "adaptive"}
        legacy = next(request for request in pair if request.arm == "legacy")
        adaptive = next(request for request in pair if request.arm == "adaptive")
        assert legacy.prompt == adaptive.prompt == "same prompt"
        assert legacy.options["adaptiveRendering"] is False
        assert adaptive.options["adaptiveRendering"] is True
        differing = {key for key in legacy.options if legacy.options[key] != adaptive.options[key]}
        assert differing == {"adaptiveRendering"}


def test_incomplete_pairs_are_reported_not_pooled() -> None:
    attempts = [_attempt("t", 0, "legacy", True), _attempt("t", 1, "adaptive", True)]
    report = EVAL.paired_analysis(attempts, seed=1)
    assert report["pairs"] == 0
    assert sorted(report["unmatched_or_missing"]) == ["t:0", "t:1"]


def test_live_refusal_happens_before_any_executor() -> None:
    config = EVAL.EvalConfig(model="m", workspace=Path("."))
    request = EVAL.ArmRequest(
        task=EVAL.Task(task_id="t", prompt="p"),
        trial=0,
        arm="legacy",
        order=0,
        config=config,
        options=EVAL.bridge_options(config, "legacy"),
        prompt="p",
    )
    calls: list[Any] = []
    with pytest.raises(RuntimeError, match="refusing live evaluation"):
        EVAL.live_transport(request, executor=lambda *a, **k: calls.append(a), env={})
    assert calls == []
    limits = {"TERSE_EVAL_MAX_TOKENS": "10", "TERSE_EVAL_MAX_WALL_SECONDS": "5"}
    assert EVAL.live_ready({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m"})[0] is False
    assert EVAL.live_ready({"TERSE_LIVE_EVAL": "1", "TERSE_EVAL_MODEL": "m", **limits})[0] is True


def test_live_transport_writes_exact_arm_options(tmp_path: Path) -> None:
    root = tmp_path / "root"
    root.mkdir()
    (root / "a.py").write_text("x = 1\n")
    config = EVAL.EvalConfig(model="m", workspace=root)
    env = {
        "TERSE_LIVE_EVAL": "1",
        "TERSE_EVAL_MODEL": "m",
        "TERSE_EVAL_MAX_TOKENS": "10",
        "TERSE_EVAL_MAX_WALL_SECONDS": "5",
    }
    observed = []

    def executor(command: Any, *, workspace: Path, home: Path, env_extra: Any = None) -> Any:
        payload = json.loads((workspace / "opencode.json").read_text())
        observed.append(payload["plugins"][0]["options"])
        return subprocess.CompletedProcess(command, 0, stdout="", stderr="")

    for arm in ("legacy", "adaptive"):
        request = EVAL.ArmRequest(
            task=EVAL.Task(task_id="t", prompt="p"),
            trial=0,
            arm=arm,
            order=0,
            config=config,
            options=EVAL.bridge_options(config, arm),
            prompt="p",
        )
        output, usage = EVAL.live_transport(request, executor=executor, env=env, root=root)
        assert output == ""
        assert usage.provenance == "unavailable"
    legacy, adaptive = observed
    assert legacy["adaptiveRendering"] is False
    assert adaptive["adaptiveRendering"] is True
    assert {k: v for k, v in legacy.items() if k != "adaptiveRendering"} == {
        k: v for k, v in adaptive.items() if k != "adaptiveRendering"
    }


def test_load_tasks_reads_the_manifest(tmp_path: Path) -> None:
    manifest = tmp_path / "tasks.json"
    manifest.write_text(
        json.dumps(
            [
                {
                    "task_id": "t",
                    "prompt": "p",
                    "records": [
                        {
                            "path": "a.py",
                            "symbol": "s",
                            "line": 3,
                            "numbers": {"value": {"lexeme": "1e-400", "category": "float"}},
                        }
                    ],
                }
            ]
        )
    )
    tasks = EVAL.load_tasks(manifest)
    assert tasks[0].records[0].numbers[0][1] == EVAL.NumberToken("1e-400", "float")
    assert tasks[0].response_contract == EVAL.RESPONSE_CONTRACT
