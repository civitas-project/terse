"""V01: the evaluator-generated harness configuration actually routes to Terse.

This runs the installed OpenCode harness against a deterministic synthetic
OpenAI-compatible upstream through a real loopback interceptor. It makes no
external model request: the upstream is local and the provider base URL is the
project-scoped one written by the evaluator.
"""

from __future__ import annotations

import importlib.util
import json
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "eval_paired_harness_config", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)

OPENCODE = shutil.which("opencode")
pytestmark = pytest.mark.skipif(OPENCODE is None, reason="opencode harness is not installed")


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def _event(delta: dict[str, object], finish: str | None = None) -> bytes:
    payload = {
        "id": "chatcmpl-config-probe",
        "object": "chat.completion.chunk",
        "model": "synthetic",
        "choices": [{"index": 0, "delta": delta, "finish_reason": finish}],
    }
    return b"data: " + json.dumps(payload).encode() + b"\n\n"


class _Upstream:
    def __init__(self) -> None:
        self.paths: list[str] = []
        owner = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def do_POST(self) -> None:  # noqa: N802 - stdlib hook
                length = int(self.headers.get("content-length") or 0)
                self.rfile.read(length)
                owner.paths.append(self.path)
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Transfer-Encoding", "chunked")
                self.send_header("x-request-id", f"synthetic-{len(owner.paths)}")
                self.end_headers()
                events = [
                    _event({"role": "assistant", "content": "config-probe"}),
                    _event({}, finish="stop"),
                    b'data: {"choices":[],"usage":{"prompt_tokens":5,'
                    b'"completion_tokens":2,"total_tokens":7}}\n\n',
                    b"data: [DONE]\n\n",
                ]
                for event in events:
                    self.wfile.write(_chunk(event))
                self.wfile.write(b"0\r\n\r\n")
                self.wfile.flush()

            def log_message(self, *args: object) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.port = int(self.server.server_address[1])
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=10)


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _wait_port(port: int, process: subprocess.Popen[str], *, timeout_s: float = 30) -> None:
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if process.poll() is not None:
            detail = process.stderr.read() if process.stderr is not None else ""
            raise AssertionError(f"interceptor exited early: {detail[-400:]}")
        with socket.socket() as sock:
            if sock.connect_ex(("127.0.0.1", port)) == 0:
                return
        time.sleep(0.05)
    raise AssertionError(f"interceptor did not listen on {port}")


def test_evaluator_config_routes_installed_harness_to_chat_completions(
    tmp_path: Path,
) -> None:
    assert OPENCODE is not None
    workspace = tmp_path / "workspace"
    workspace.mkdir()
    upstream = _Upstream()
    interceptor_port = _free_port()
    records = tmp_path / "intercept.jsonl"
    interceptor = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "terse",
            "intercept",
            "--workspace",
            str(workspace),
            "--upstream",
            f"http://127.0.0.1:{upstream.port}/v1/chat/completions",
            "--port",
            str(interceptor_port),
            "--record",
            str(records),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        _wait_port(interceptor_port, interceptor)
        plan = ev.InterceptorPlan(
            upstream_url=f"http://127.0.0.1:{upstream.port}/v1/chat/completions",
            provider_id="opencode",
            model_id="subq-savant-1.4-free",
        )
        ev._write_interceptor_config(workspace, plan, interceptor_port)
        config_home = tmp_path / "xdg-config"
        config_home.mkdir()
        env = dict(os.environ)
        env.update(
            {
                "OPENCODE_API_KEY": "offline-synthetic",
                # Keep the user's global harness configuration out of the run;
                # cached harness data stays available.
                "XDG_CONFIG_HOME": str(config_home),
            }
        )
        proc = subprocess.run(
            [
                OPENCODE,
                "--standalone",
                "run",
                "--archived",
                "--auto",
                "--format",
                "json",
                "-m",
                "opencode/subq-savant-1.4-free",
                "Reply with exactly: config-probe",
            ],
            cwd=workspace,
            env=env,
            capture_output=True,
            text=True,
            timeout=180,
            check=False,
        )
        assert proc.returncode == 0, proc.stderr[-1000:]
        assert upstream.paths, "the harness never reached the synthetic upstream"
        assert all(path == "/v1/chat/completions" for path in upstream.paths)
        assert records.is_file(), "the interceptor wrote no request-boundary records"
        arm, verified = ev._interceptor_arm_configuration(
            workspace, "native", plan, records, interceptor_port
        )
        assert arm == "interceptor-observe"
        assert verified is True
        measurement = ev._read_interceptor_records(records)
        assert measurement.requests >= 1
        assert measurement.provider_missing == 0
        assert measurement.provider_total is not None
        assert measurement.unattributed_requests == 0
        assert measurement.provenance_violations == 0
    finally:
        interceptor.terminate()
        try:
            interceptor.wait(timeout=10)
        except subprocess.TimeoutExpired:
            interceptor.kill()
            interceptor.wait()
        upstream.close()
