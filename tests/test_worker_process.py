"""NDJSON v1 worker process tests: real child, real pipes, temp workspaces."""

from __future__ import annotations

import json
import os
import re
import select
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

from terse.application import TerseService

PYTEST_BIG = (
    "tests/test_pad.py .....\n" * 40
    + """FAILED tests/test_a.py::test_alloc - assert 112 == 128
E       assert 112 == 128
========================= 1 failed, 3 passed in 0.42s =========================
"""
)


def _start(workspace: Path, *extra: str) -> subprocess.Popen[bytes]:
    return subprocess.Popen(
        [
            sys.executable,
            "-m",
            "terse",
            "worker",
            "--workspace",
            str(workspace),
            *extra,
        ],
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
    )


def _read_frame(proc: subprocess.Popen[bytes], timeout: float = 60.0) -> dict[str, Any]:
    assert proc.stdout is not None
    deadline = time.monotonic() + timeout
    data = b""
    while not data.endswith(b"\n"):
        remaining = deadline - time.monotonic()
        assert remaining > 0, f"timed out waiting for a frame; stderr={_stderr(proc)!r}"
        ready, _, _ = select.select([proc.stdout], [], [], remaining)
        assert ready, "timed out waiting for a frame"
        chunk = os.read(proc.stdout.fileno(), 1)
        assert chunk, f"worker closed stdout; stderr={_stderr(proc)!r}"
        data += chunk
    return json.loads(data)


def _stderr(proc: subprocess.Popen[bytes]) -> str:
    assert proc.stderr is not None
    ready, _, _ = select.select([proc.stderr], [], [], 0)
    return proc.stderr.read().decode("utf-8", "replace") if ready else ""


def _send(proc: subprocess.Popen[bytes], frame: dict[str, Any]) -> None:
    assert proc.stdin is not None
    proc.stdin.write(json.dumps(frame).encode() + b"\n")
    proc.stdin.flush()


def _send_raw(proc: subprocess.Popen[bytes], data: bytes) -> None:
    assert proc.stdin is not None
    proc.stdin.write(data)
    proc.stdin.flush()


def _request(request_id: str, payload: dict[str, Any], op: str = "filter") -> dict[str, Any]:
    return {"v": 1, "type": "request", "id": request_id, "op": op, "payload": payload}


def _shutdown(proc: subprocess.Popen[bytes], request_id: str = "s1") -> None:
    _send(proc, {"v": 1, "type": "shutdown", "id": request_id})
    bye = _read_frame(proc)
    assert bye == {"v": 1, "type": "bye", "id": request_id}
    assert proc.wait(timeout=30) == 0


def test_worker_pass_transform_recover_and_shutdown(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send(proc, _request("g1-1", {"tool": "bash", "output": "2 passed\n"}))
        assert _read_frame(proc) == {
            "v": 1,
            "type": "response",
            "id": "g1-1",
            "action": "pass",
        }
        _send(
            proc,
            _request(
                "g1-2",
                {
                    "tool": "bash",
                    "command": "pytest -v",
                    "output": PYTEST_BIG,
                    "status": "failure",
                    "exit_code": 1,
                    "snapshot_original": True,
                },
            ),
        )
        transformed = _read_frame(proc)
        assert transformed["action"] == "transform"
        assert transformed["id"] == "g1-2"
        ref = transformed["recover_ref"]
        assert re.fullmatch(r"blob:[0-9a-f]{64}", ref)
        assert ref in transformed["output"]
        recovered = TerseService(workspace).recover(ref)
        assert recovered.status == "ok"
        assert recovered.data == PYTEST_BIG.encode("utf-8")
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_worker_rejects_workspace_override_and_unsupported_op(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send(
            proc,
            _request(
                "g1-1",
                {"tool": "bash", "output": "x", "workspace": "/somewhere/else"},
            ),
        )
        assert _read_frame(proc) == {
            "v": 1,
            "type": "response",
            "id": "g1-1",
            "action": "error",
            "error": "bad_request",
        }
        _send(proc, _request("g1-2", {}, op="recover"))
        assert _read_frame(proc) == {
            "v": 1,
            "type": "response",
            "id": "g1-2",
            "action": "error",
            "error": "unsupported_op",
        }
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_worker_retires_on_malformed_frame(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send_raw(proc, b"this is not json\n")
        assert proc.wait(timeout=30) == 1
        assert b"malformed_json" in _drain_stderr(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


def _drain_stderr(proc: subprocess.Popen[bytes]) -> bytes:
    assert proc.stderr is not None
    return proc.stderr.read()


def test_worker_eof_between_frames_is_clean(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    assert proc.stdin is not None
    proc.stdin.close()
    assert proc.wait(timeout=30) == 0


def test_worker_eof_within_frame_is_failure(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    _send_raw(proc, b'{"v":1,"type":"req')
    assert proc.stdin is not None
    proc.stdin.close()
    assert proc.wait(timeout=30) == 1
    assert b"eof_within_frame" in _drain_stderr(proc)


def test_worker_idle_expiry_exits_cleanly(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace, "--idle-timeout-seconds", "0.5")
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    assert proc.wait(timeout=30) == 0


def test_worker_fails_closed_on_root_replacement(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        workspace.rename(tmp_path / "ws-old")
        workspace.mkdir()
        _send(proc, _request("g1-1", {"tool": "bash", "output": "2 passed\n"}))
        refused = _read_frame(proc)
        assert refused == {
            "v": 1,
            "type": "response",
            "id": "g1-1",
            "action": "error",
            "error": "internal_error",
        }
        assert proc.wait(timeout=30) == 1
    finally:
        if proc.poll() is None:
            proc.kill()


def test_worker_user_data_cannot_inject_frames(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        fake = '{"v":1,"type":"shutdown","id":"fake"}\n'
        _send(
            proc,
            _request(
                "g1-1",
                {
                    "tool": "bash",
                    "command": "pytest -v",
                    "output": PYTEST_BIG + fake,
                    "snapshot_original": True,
                },
            ),
        )
        reply = _read_frame(proc)
        assert reply["type"] == "response" and reply["id"] == "g1-1"
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_worker_repeated_requests_and_restart(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        for i in range(3):
            _send(
                proc,
                _request(
                    f"g1-{i}",
                    {
                        "tool": "bash",
                        "command": "pytest -v",
                        "output": PYTEST_BIG,
                        "snapshot_original": True,
                    },
                ),
            )
            reply = _read_frame(proc)
            assert reply["id"] == f"g1-{i}"
            if reply["action"] == "transform":
                assert TerseService(workspace).recover(reply["recover_ref"]).data == (
                    PYTEST_BIG.encode()
                )
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()

    # Simulated crash / PID reuse: a fresh worker binds fresh state.
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send(proc, _request("g2-1", {"tool": "bash", "output": "2 passed\n"}))
        assert _read_frame(proc)["action"] == "pass"
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


@pytest.mark.parametrize("content", [PYTEST_BIG, "2 passed\n"])
def test_worker_matches_one_shot_decision(tmp_path: Path, content: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    payload = {
        "tool": "bash",
        "command": "pytest -v",
        "output": content,
        "snapshot_original": True,
    }
    one_shot = json.loads(
        subprocess.run(
            [
                sys.executable,
                "-m",
                "terse",
                "filter-output",
                "--workspace",
                str(workspace),
            ],
            input=json.dumps(payload).encode(),
            capture_output=True,
            check=True,
        ).stdout
    )
    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send(proc, _request("g1-1", payload))
        worker_reply = _read_frame(proc)
        assert worker_reply["action"] == one_shot["action"]
        if one_shot["action"] == "transform":
            assert worker_reply["recover_ref"] == one_shot["recover_ref"]
            assert worker_reply["output"] == one_shot["output"]
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


# -- M10: exact JSON literals survive every real transport -------------------

NUMERIC_LITERALS = (
    "1e-400",
    "1e400",
    "1.234567890123456789",
    "-0",
    "-0.000",
    "1.20E+003",
    "9007199254740993",
)


def _numeric_json(literal: str) -> str:
    return (
        "[\n"
        + ",\n".join(
            '    {   "n":    ' + literal + ',     "line":    ' + str(i) + "     }"
            for i in range(160)
        )
        + "\n]"
    )


def _adaptive_payload(source: str) -> dict[str, Any]:
    return {
        "tool": "bash",
        "command": "cat report.json",
        "output": source,
        "status": "success",
        "exit_code": 0,
        "snapshot_original": True,
        "adaptive": True,
    }


def _oneshot(workspace: Path, payload: dict[str, Any]) -> dict[str, Any]:
    proc = subprocess.run(
        [sys.executable, "-m", "terse", "filter-output", "--workspace", str(workspace)],
        input=json.dumps(payload).encode(),
        capture_output=True,
        check=True,
    )
    return json.loads(proc.stdout)


@pytest.mark.parametrize("literal", NUMERIC_LITERALS)
def test_oneshot_and_worker_preserve_numeric_literals(tmp_path: Path, literal: str) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = _numeric_json(literal)
    payload = _adaptive_payload(source)
    oneshot = _oneshot(workspace, payload)
    assert oneshot["action"] == "transform", oneshot
    visible, _, _ = oneshot["output"].partition("\nOriginal authorized output:")
    assert re.findall(r'"n":([^,}]+)', visible) == [literal] * 160
    service = TerseService(workspace)
    recovered = service.recover(oneshot["recover_ref"])
    assert recovered.status == "ok" and recovered.data == source.encode()

    proc = _start(workspace)
    assert _read_frame(proc) == {"v": 1, "type": "ready"}
    try:
        _send(proc, _request("m10-1", payload))
        reply = _read_frame(proc)
        assert reply["action"] == "transform"
        assert reply["output"] == oneshot["output"]
        assert reply["recover_ref"] == oneshot["recover_ref"]
        _shutdown(proc)
    finally:
        if proc.poll() is None:
            proc.kill()


def test_oneshot_unpaired_surrogate_passes_through(tmp_path: Path) -> None:
    workspace = tmp_path / "ws"
    workspace.mkdir()
    source = '{"broken": "' + "\ud800" + '", "pad": "' + "x" * 2000 + '"}'
    proc = subprocess.run(
        [sys.executable, "-m", "terse", "filter-output", "--workspace", str(workspace)],
        input=json.dumps(_adaptive_payload(source)).encode(),
        capture_output=True,
        check=True,
    )
    reply = json.loads(proc.stdout)
    assert reply["action"] == "pass"
    assert reply["output"] == source
