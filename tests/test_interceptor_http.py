"""Real loopback HTTP integration for streaming failure and resource bounds.

Unlike the ASGI-transport fixtures, these tests run the interceptor under
uvicorn on a real TCP socket and talk to it with a real HTTP client against a
raw socket upstream. That is what makes downstream-observable failure
semantics and connection cleanup verifiable.
"""

from __future__ import annotations

import socket
import threading
import time
from collections.abc import Callable
from pathlib import Path

import httpx2
import pytest
import uvicorn

from terse.interceptor import InterceptorConfig, RequestInterceptor

SSE_CHUNK = b'data: {"choices":[{"delta":{"content":"partial"}}]}\n\n'
SSE_DONE = b"data: [DONE]\n\n"


def _chunk(data: bytes) -> bytes:
    return f"{len(data):x}\r\n".encode() + data + b"\r\n"


def _read_request(conn: socket.socket) -> bytes:
    conn.settimeout(10)
    data = b""
    while b"\r\n\r\n" not in data:
        piece = conn.recv(65536)
        if not piece:
            return b""
        data += piece
    head, _, body = data.partition(b"\r\n\r\n")
    length = 0
    for line in head.split(b"\r\n")[1:]:
        name, _, value = line.partition(b":")
        if name.strip().lower() == b"content-length":
            length = int(value.strip())
    while len(body) < length:
        piece = conn.recv(65536)
        if not piece:
            break
        body += piece
    return body


def _wait_for_peer_close(conn: socket.socket, *, limit: float = 10.0) -> None:
    deadline = time.monotonic() + limit
    conn.settimeout(0.2)
    while time.monotonic() < deadline:
        try:
            if conn.recv(4096) == b"":
                return
        except TimeoutError:
            continue
        except OSError:
            return
    raise TimeoutError("peer never closed the upstream connection")


Behavior = Callable[[socket.socket], None]


class RawUpstream:
    """One-request raw HTTP/1.1 upstream with explicit wire behavior."""

    def __init__(self, behavior: Behavior) -> None:
        self._behavior = behavior
        self._socket = socket.socket()
        self._socket.bind(("127.0.0.1", 0))
        self._socket.listen(4)
        self.port = int(self._socket.getsockname()[1])
        self.finished = threading.Event()
        self.body = b""
        self.error: BaseException | None = None
        self._thread = threading.Thread(target=self._serve, daemon=True)
        self._thread.start()

    def _serve(self) -> None:
        try:
            conn, _ = self._socket.accept()
            with conn:
                self.body = _read_request(conn)
                self._behavior(conn)
        except BaseException as exc:  # noqa: BLE001 - reported by the test
            self.error = exc
        finally:
            self.finished.set()

    def close(self) -> None:
        self._socket.close()
        self._thread.join(timeout=10)


def _start_interceptor(
    path: Path, upstream_port: int, **overrides: object
) -> tuple[uvicorn.Server, int, threading.Thread]:
    values: dict[str, object] = {
        "upstream_url": f"http://127.0.0.1:{upstream_port}/v1/chat/completions",
        "record_path": path / "records.jsonl",
    }
    values.update(overrides)
    config = InterceptorConfig(**values)  # type: ignore[arg-type]
    server = uvicorn.Server(
        uvicorn.Config(
            RequestInterceptor(config).app(),
            host="127.0.0.1",
            port=0,
            log_level="warning",
            access_log=False,
        )
    )
    thread = threading.Thread(target=server.run, daemon=True)
    thread.start()
    deadline = time.monotonic() + 20
    while not server.started:
        if time.monotonic() > deadline:
            raise TimeoutError("interceptor never started")
        time.sleep(0.02)
    socket_entry = server.servers[0].sockets[0]
    return server, int(socket_entry.getsockname()[1]), thread


def _stop_interceptor(server: uvicorn.Server, thread: threading.Thread) -> None:
    server.should_exit = True
    thread.join(timeout=20)
    if thread.is_alive():
        raise TimeoutError("interceptor never stopped")


def _records(path: Path) -> list[dict[str, object]]:
    if not path.exists():
        return []
    import json

    return [json.loads(line) for line in path.read_text().splitlines()]


def _wait_record(path: Path, *, timeout: float = 10.0) -> dict[str, object]:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        records = _records(path)
        if records:
            return records[0]
        time.sleep(0.02)
    raise TimeoutError("no measurement record was written")


def test_normal_stream_completes_over_real_http(tmp_path: Path) -> None:
    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        conn.sendall(_chunk(SSE_CHUNK) + _chunk(SSE_DONE) + b"0\r\n\r\n")
        _wait_for_peer_close(conn)

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port)
    try:
        with (
            httpx2.Client(timeout=10) as client,
            client.stream(
                "POST",
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": []},
            ) as response,
        ):
            body = b"".join(response.iter_bytes())
        assert body == SSE_CHUNK + SSE_DONE
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["stream_outcome"] == "complete"
    finally:
        _stop_interceptor(server, thread)
        upstream.close()


def test_upstream_interruption_is_visible_to_the_downstream_client(tmp_path: Path) -> None:
    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        conn.sendall(_chunk(SSE_CHUNK))
        # Abrupt close without a terminal chunk: neither [DONE] nor a
        # terminating zero-length chunk reaches the interceptor.

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port)
    received = b""
    try:
        with (
            httpx2.Client(timeout=10) as client,
            pytest.raises(httpx2.HTTPError),
            client.stream(
                "POST",
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": []},
            ) as response,
        ):
            for piece in response.iter_bytes():
                received += piece
        assert received == SSE_CHUNK
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["stream_outcome"] == "upstream_error"
        assert record["response_bytes"] == len(SSE_CHUNK)
        assert record["error"] is not None
    finally:
        _stop_interceptor(server, thread)
        upstream.close()


def test_clean_upstream_eof_without_terminal_evidence_is_not_completion(
    tmp_path: Path,
) -> None:
    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        conn.sendall(_chunk(SSE_CHUNK) + b"0\r\n\r\n")

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port)
    try:
        with (
            httpx2.Client(timeout=10) as client,
            pytest.raises(httpx2.HTTPError),
            client.stream(
                "POST",
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": []},
            ) as response,
        ):
            b"".join(response.iter_bytes())
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["stream_outcome"] == "incomplete"
        assert record["error"] == "incomplete_stream"
    finally:
        _stop_interceptor(server, thread)
        upstream.close()


def test_client_disconnect_closes_upstream_and_is_recorded(tmp_path: Path) -> None:
    peer_closed = threading.Event()

    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: text/event-stream\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        conn.sendall(_chunk(SSE_CHUNK))
        conn.settimeout(0.2)
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            try:
                if conn.recv(4096) == b"":
                    peer_closed.set()
                    return
            except TimeoutError:
                continue
            except OSError:
                peer_closed.set()
                return
        raise TimeoutError("interceptor never closed the upstream connection")

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port)
    try:
        with (
            httpx2.Client(timeout=10) as client,
            client.stream(
                "POST",
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": []},
            ) as response,
        ):
            iterator = response.iter_bytes()
            assert next(iterator) == SSE_CHUNK
            # Closing the response/client is the real disconnect.
        assert peer_closed.wait(timeout=10)
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["stream_outcome"] in ("client_cancelled", "client_disconnected")
    finally:
        _stop_interceptor(server, thread)
        upstream.close()


def test_streaming_error_envelope_is_bounded(tmp_path: Path) -> None:
    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 500 Internal Server Error\r\ncontent-type: application/json\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        payload = b"x" * 4096
        try:
            for _ in range(1024):
                conn.sendall(_chunk(payload))
        except OSError:
            return
        finally:
            conn.settimeout(10)

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port, max_response_bytes=64)
    try:
        with httpx2.Client(timeout=10) as client:
            response = client.post(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "stream": True, "messages": []},
            )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_response_too_large"
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["error"] == "response_too_large"
        assert record["stream_outcome"] == "upstream_error"
    finally:
        _stop_interceptor(server, thread)
        upstream.close()


def test_buffered_observation_stops_at_the_bound_and_closes_upstream(
    tmp_path: Path,
) -> None:
    peer_closed = threading.Event()

    def behavior(conn: socket.socket) -> None:
        conn.sendall(
            b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\n"
            b"transfer-encoding: chunked\r\n\r\n"
        )
        payload = b"y" * 1024
        conn.settimeout(0.2)
        deadline = time.monotonic() + 30
        try:
            while time.monotonic() < deadline:
                conn.sendall(_chunk(payload))
        except OSError:
            peer_closed.set()
        finally:
            conn.settimeout(10)

    upstream = RawUpstream(behavior)
    server, port, thread = _start_interceptor(tmp_path, upstream.port, max_response_bytes=128)
    try:
        with httpx2.Client(timeout=10) as client:
            response = client.post(
                f"http://127.0.0.1:{port}/v1/chat/completions",
                json={"model": "m", "messages": []},
            )
        assert response.status_code == 502
        assert response.json()["error"]["code"] == "upstream_response_too_large"
        assert peer_closed.wait(timeout=10)
        record = _wait_record(tmp_path / "records.jsonl")
        assert record["error"] == "response_too_large"
    finally:
        _stop_interceptor(server, thread)
        upstream.close()
