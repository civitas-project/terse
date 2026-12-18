"""M19: every measured request is keyed before dispatch and verified alone."""

from __future__ import annotations

import hashlib
import importlib.util
import shutil
import sys
from pathlib import Path
from typing import Any

import pytest

REPO = Path(__file__).resolve().parent.parent


def _load_benchmark() -> Any:
    spec = importlib.util.spec_from_file_location(
        "worker_paired_records", REPO / "benchmarks" / "worker_paired.py"
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


BENCH = _load_benchmark()

REF_A = "blob:" + "a" * 64
REF_B = "blob:" + "b" * 64
REF_FOREIGN = "blob:" + "f" * 64


def _sha(text: str) -> str:
    return hashlib.sha256(text.encode()).hexdigest()


def _record(
    ordinal: int,
    *,
    text: str = "input",
    changed: bool = True,
    refs: tuple[str, ...] = (),
    visible: str | None = None,
    omit_visible: bool = False,
    outcome: str = "success",
    probe: bool = False,
    warmup: bool = False,
    workload: str = "w",
    transport: str = "worker",
    renderer: str = "legacy",
    run: str = "run-0001",
) -> dict[str, Any]:
    if changed and visible is None and not omit_visible:
        visible = text  # a meaning-preserving reduction unless stated otherwise
    output = text if not changed else (visible if visible is not None else text + "-out")
    record: dict[str, Any] = {
        "run": run,
        "phase": "sequential",
        "workload": workload,
        "trial": 0,
        "hook": "execute.after",
        "transport": transport,
        "renderer": renderer,
        "ordinal": ordinal,
        "warmup": warmup,
        "probe": probe,
        "inputSha256": _sha(text),
        "inputBytes": len(text.encode()),
        "outputSha256": _sha(output),
        "outputBytes": len(output.encode()),
        "latencyMs": 1.0,
        "changed": changed,
        "outcome": outcome,
        "blobCandidates": list(refs),
        "preexistingBlobCandidates": [],
    }
    if changed and visible is not None:
        record["visibleText"] = visible
    return record


def _verify(
    records: list[dict[str, Any]],
    originals: list[str],
    recover: dict[str, bytes | None],
    intended: str = "transform",
) -> None:
    mapping = {
        BENCH._record_key(record): originals[record["ordinal"]].encode() for record in records
    }
    BENCH._verify_requests(records, mapping, lambda record: intended, recover.__getitem__)


def test_valid_shared_reference_passes() -> None:
    records = [_record(i, text="same", refs=(REF_A,)) for i in range(3)]
    _verify(records, ["same", "same", "same"], {REF_A: b"same"})
    assert all(record["recovery_ok"] for record in records)
    assert all(record["visible_meaning_ok"] for record in records)


def test_swapped_handles_fail_for_both_requests() -> None:
    records = [_record(0, text="A", refs=(REF_B,)), _record(1, text="B", refs=(REF_A,))]
    _verify(records, ["A", "B"], {REF_A: b"A", REF_B: b"B"})
    assert [record["recovery_ok"] for record in records] == [False, False]
    assert [record["recovery_reason"] for record in records] == ["wrong-original", "wrong-original"]


def test_missing_marker_on_one_of_five_fails_that_request() -> None:
    records = [_record(i, text="same", refs=(REF_A,)) for i in range(5)]
    records[3]["blobCandidates"] = []
    _verify(records, ["same"] * 5, {REF_A: b"same"})
    assert records[3]["recovery_ok"] is False
    assert records[3]["recovery_reason"] == "missing-marker"
    assert sum(1 for record in records if record["recovery_ok"]) == 4


def test_repeated_reference_for_different_originals_fails() -> None:
    records = [_record(0, text="A", refs=(REF_A,)), _record(1, text="B", refs=(REF_A,))]
    _verify(records, ["A", "B"], {REF_A: b"A"})
    assert records[0]["recovery_ok"] is True
    assert records[1]["recovery_ok"] is False


def test_cross_workspace_reference_fails() -> None:
    records = [_record(0, text="A", refs=(REF_FOREIGN,))]
    _verify(records, ["A"], {REF_FOREIGN: None})
    assert records[0]["recovery_ok"] is False
    assert records[0]["recovery_reason"] == "unrecoverable-marker"


def test_fake_blob_string_in_input_is_not_authoritative() -> None:
    fake = "blob:" + "c" * 64
    original = f"text with fake {fake}"
    records = [
        _record(0, text=original, refs=(fake, REF_A), visible=f"reduced {fake} blob:{'a' * 64}")
    ]
    _verify(records, [original], {fake: None, REF_A: original.encode()})
    assert records[0]["recovery_ok"] is True


def test_two_recoverable_markers_are_ambiguous() -> None:
    records = [_record(0, text="A", refs=(REF_A, REF_B))]
    _verify(records, ["A"], {REF_A: b"A", REF_B: b"A"})
    assert records[0]["recovery_ok"] is False
    assert records[0]["recovery_reason"] == "ambiguous-marker"


def test_wrong_visible_text_with_correct_recovery_is_flagged() -> None:
    original = '{"rows": [{"path": "a.py", "line": 1}]}'
    visible = (
        '{"rows": [{"path": "a.py", "line": 2}]}' + f"\n[exact original retained: ref={REF_A}]"
    )
    records = [_record(0, text=original, refs=(REF_A,), visible=visible, workload="nested_data")]
    _verify(records, [original], {REF_A: original.encode()})
    assert records[0]["recovery_ok"] is True
    assert records[0]["visible_meaning_ok"] is False


def test_out_of_order_completion_joins_by_key() -> None:
    records = [
        _record(2, text="C", refs=(REF_A,)),
        _record(0, text="A", refs=(REF_A,)),
        _record(1, text="B", refs=(REF_A,)),
    ]
    _verify(records, ["A", "B", "C"], {REF_A: b"A"})
    assert [record["recovery_ok"] for record in records] == [False, True, False]


def test_duplicate_keys_are_reported() -> None:
    records = [_record(0, text="A", refs=(REF_A,)), _record(0, text="A", refs=(REF_A,))]
    _verify(records, ["A", "A"], {REF_A: b"A"})
    summary = BENCH._aggregate_verdicts(records)
    assert summary["unique_keys"] == 1
    assert len(summary["duplicate_keys"]) == 1


def test_absent_key_field_is_rejected() -> None:
    record = _record(0)
    del record["run"]
    with pytest.raises(KeyError):
        BENCH._record_key(record)


def test_unexpected_fallback_and_transform_are_per_request() -> None:
    records = [
        _record(0, changed=True),
        _record(1, changed=False),
        _record(2, changed=True),
    ]
    keys = [BENCH._record_key(record) for record in records]
    intended = {keys[0]: "transform", keys[1]: "transform", keys[2]: "pass"}
    mapping = {key: b"input" for key in keys}
    BENCH._verify_requests(
        records, mapping, lambda record: intended[BENCH._record_key(record)], lambda ref: None
    )
    assert records[1]["unexpected_fallback"] is True
    assert records[2]["unexpected_transform"] is True
    summary = BENCH._aggregate_verdicts(records)
    assert len(summary["unexpected_fallbacks"]) == 1
    assert len(summary["unexpected_transforms"]) == 1


def test_count_correct_but_wrong_request_transformed() -> None:
    records = [_record(i, changed=(i in (0, 1))) for i in range(4)]
    keys = [BENCH._record_key(record) for record in records]
    intended = {keys[0]: "transform", keys[1]: "transform", keys[2]: "transform", keys[3]: "pass"}
    mapping = {key: b"input" for key in keys}
    BENCH._verify_requests(
        records, mapping, lambda record: intended[BENCH._record_key(record)], lambda ref: None
    )
    summary = BENCH._aggregate_verdicts(records)
    assert len(summary["unexpected_fallbacks"]) == 1
    assert summary["unexpected_fallbacks"][0].endswith("#2")


STUB_BRIDGE = r"""
export default {
  async setup(ctx: any) {
    await ctx.tool.hook("execute.after", async (event: any) => {
      const slow = String(event.result).includes("SLOW");
      await new Promise((resolve) => setTimeout(resolve, slow ? 40 : 1));
      event.result = "reduced:" + event.result;
    });
    return async () => {};
  },
};
"""

MARKER_STUB_BRIDGE = r"""
export default {
  async setup(ctx: any) {
    await ctx.tool.hook("execute.after", async (event: any) => {
      event.result = event.result + "\nterse-filtered: stub";
    });
    return async () => {};
  },
};
"""


@pytest.mark.skipif(shutil.which("bun") is None, reason="bun is required for the TS harness")
def test_harness_keys_each_record_before_dispatch(tmp_path: Path) -> None:
    work = tmp_path / "work"
    (work / "bridge").mkdir(parents=True)
    (work / "bridge" / "index.ts").write_text(STUB_BRIDGE)
    (work / "harness.ts").write_text(BENCH.HARNESS)
    ws = tmp_path / "ws"
    ws.mkdir()
    run = BENCH._run_bridge(
        work,
        ws,
        sys.executable,
        "worker",
        ["SLOW", "fast"],
        warmup=0,
        concurrency=2,
        wrapper_log=tmp_path / "starts.log",
        phase="test",
        workload="stub",
        trial=0,
    )
    records = run["records"]
    assert [record["ordinal"] for record in records] == [0, 1]
    assert records[0]["inputSha256"] == _sha("SLOW")
    assert records[1]["inputSha256"] == _sha("fast")
    # Dispatch order is preserved in the record list even though "fast"
    # completed first: the slow request kept its own latency.
    assert records[0]["latencyMs"] > records[1]["latencyMs"]
    assert all(record["changed"] for record in records)
    assert all(record["outcome"] == "success" for record in records)


# -- M25-M32 audit: visible evidence, typed literals and the V1 hook ----------

PYTEST_LOG = (
    "tests/test_pad.py .....\n" * 3
    + "FAILED tests/test_a.py::test_alloc - assert 112 == 128\n"
    + "E       assert 112 == 128\n"
    + "========================= 1 failed, 3 passed in 0.42s =========================\n"
)


def test_missing_visible_text_is_unproven_not_success() -> None:
    records = [_record(0, text="A", refs=(REF_A,), omit_visible=True)]
    _verify(records, ["A"], {REF_A: b"A"})
    assert records[0]["recovery_ok"] is True
    assert records[0]["visible_meaning_ok"] is False
    assert records[0]["visible_meaning_status"] == "UNPROVEN"
    assert records[0]["visible_meaning_reason"] == "missing-visible-text"


@pytest.mark.parametrize(
    ("good", "bad"),
    [
        ('{"n": 1}', '{"n": 42}'),
        ('{"n": -0}', '{"n": 0}'),
        ('{"n": 1}', '{"n": true}'),
        ('{"n": 1.20E+003}', '{"n": 1200}'),
        ('{"n": 1e-400}', '{"n": 0.0}'),
        ('{"n": 9007199254740993}', '{"n": 9007199254740992}'),
    ],
)
def test_json_meaning_uses_typed_literal_tokens(good: str, bad: str) -> None:
    assert BENCH._meaning_ok("precision_json", good.encode(), good, []) is True
    assert BENCH._meaning_ok("precision_json", good.encode(), bad, []) is False


def test_number_cannot_become_a_prefixed_string() -> None:
    original = '{"rows": [{"n": [1e-400]}]}'
    assert (
        BENCH._meaning_ok(
            "precision_json", original.encode(), '{"rows": [{"n": ["float:1e-400"]}]}', []
        )
        is False
    )


def test_failure_identity_and_cause_are_required() -> None:
    assert BENCH._meaning_ok("verbose_test_failure", PYTEST_LOG.encode(), PYTEST_LOG, []) is True
    assert BENCH._meaning_ok("verbose_test_failure", PYTEST_LOG.encode(), "FAILED", []) is False
    assert (
        BENCH._meaning_ok(
            "verbose_test_failure", PYTEST_LOG.encode(), "FAILED tests/test_a.py::test_alloc", []
        )
        is False
    )


def test_pass_through_digest_is_checked_against_the_original() -> None:
    good = _record(0, text="A", changed=False)
    good["outputSha256"] = _sha("A")
    bad = _record(1, text="B", changed=False)
    bad["outputSha256"] = _sha("other")
    _verify([good, bad], ["A", "B"], {})
    assert good["visible_meaning_ok"] is True
    assert bad["visible_meaning_ok"] is False


def test_harness_separates_preexisting_from_transform_markers(tmp_path: Path) -> None:
    fake = "blob:" + "c" * 64
    work = tmp_path / "work"
    (work / "bridge").mkdir(parents=True)
    (work / "bridge" / "index.ts").write_text(MARKER_STUB_BRIDGE)
    (work / "harness.ts").write_text(BENCH.HARNESS)
    ws = tmp_path / "ws"
    ws.mkdir()
    original = f"text with fake {fake}"
    run = BENCH._run_bridge(
        work,
        ws,
        sys.executable,
        "oneshot",
        [original],
        warmup=0,
        concurrency=1,
        wrapper_log=tmp_path / "starts.log",
        phase="test",
        workload="stub",
        trial=0,
    )
    record = run["records"][0]
    assert record["preexistingBlobCandidates"] == [fake]
    assert record["blobCandidates"] == []
    seen_refs: list[str] = []

    def recover(ref: str) -> bytes | None:
        seen_refs.append(ref)
        return None

    mapping = {BENCH._record_key(record): original.encode()}
    BENCH._verify_requests(run["records"], mapping, lambda record: "transform", recover)
    assert fake not in seen_refs  # a pre-existing marker is never a candidate
    assert record["recovery_reason"] == "missing-marker"
    assert record["visible_meaning_ok"] is True
