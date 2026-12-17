"""NDJSON v1 worker adapter: process I/O, deadlines and resource ownership.

The pure wire contract lives in ``terse.core.worker_protocol``. This module
owns everything impure: binding one trusted workspace at startup, reading
the request pipe with a single idle deadline, writing framed replies, and
closing cleanly on shutdown, idle expiry, EOF and broken pipes.

The worker exposes exactly one operation (``filter``) backed by the same
``TerseService.filter_tool_output`` used by the one-shot CLI. It never
dispatches arbitrary method names, CLI commands or shell commands.
"""

from __future__ import annotations

import contextlib
import errno
import os
import select
import time
from pathlib import Path, PurePath
from typing import Any

from terse.application import TerseService
from terse.core.optimization import is_already_transformed
from terse.core.worker_protocol import (
    IDLE_TIMEOUT_S,
    FrameSplitter,
    ProtocolError,
    encode_frame,
    make_bye,
    make_error,
    make_pass,
    make_ready,
    make_transform,
    parse_frame,
    validate_inbound,
)

_READ_SIZE = 65536
_DIAGNOSTIC_LIMIT = 4096


class _Retire(Exception):
    """The connection cannot continue; the bounded code is safe to log."""

    def __init__(self, code: str) -> None:
        self.code = code
        super().__init__(code)


class _WorkspaceGuard:
    """Per-request revalidation of the trusted root.

    Detects root replacement (device/inode change), disappearance and
    revoked read/execute access. Never caches a positive result.
    """

    def __init__(self, root: Path) -> None:
        self.root = root
        stat = os.stat(root)
        self._device = stat.st_dev
        self._inode = stat.st_ino

    def check(self) -> None:
        try:
            stat = os.stat(self.root)
        except OSError:
            raise _Retire("internal_error") from None
        if (stat.st_dev, stat.st_ino) != (self._device, self._inode):
            raise _Retire("internal_error")
        if not os.access(self.root, os.R_OK | os.X_OK):
            raise _Retire("internal_error")


class _Diagnostics:
    """Bounded, sanitized stderr diagnostics: codes only, never content."""

    def __init__(self, fd: int) -> None:
        self._fd = fd
        self._written = 0

    def note(self, code: str) -> None:
        line = f"terse worker: {code}\n".encode()
        if self._written + len(line) > _DIAGNOSTIC_LIMIT:
            return
        self._written += len(line)
        with contextlib.suppress(OSError):
            os.write(self._fd, line)


def _write_all(fd: int, data: bytes) -> None:
    view = memoryview(data)
    while view:
        written = os.write(fd, view)
        view = view[written:]


def _read_with_deadline(fd: int, deadline: float) -> bytes | None:
    """One read before ``deadline``; None on timeout, b"" on EOF."""
    while True:
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            return None
        try:
            ready, _, _ = select.select([fd], [], [], remaining)
        except InterruptedError:
            continue
        if not ready:
            return None
        return os.read(fd, _READ_SIZE)


def _service(root: Path) -> TerseService:
    return TerseService(
        root,
        snapshot_blobs=os.environ.get("TERSE_SNAPSHOT_BLOBS") == "1",
        record_decisions=os.environ.get("TERSE_EVAL_RECORD_DECISIONS") == "1",
    )


def _verified_transform(
    service: TerseService, payload: dict[str, Any], reply: dict[str, Any]
) -> bool:
    """Exact-recovery and shape checks before any reduced text is exposed."""
    output = reply.get("output")
    recover_ref = reply.get("recover_ref")
    original = payload.get("output")
    if not isinstance(output, str) or not output or not isinstance(recover_ref, str):
        return False
    if not is_already_transformed(output) or recover_ref not in output:
        return False
    if not isinstance(original, str):
        return False
    try:
        recovered = service.recover(recover_ref)
    except Exception:  # noqa: BLE001 - uncertain recovery preserves the original
        return False
    return recovered.status == "ok" and recovered.data == original.encode("utf-8")


def _handle_request(
    request_id: str, op: str, payload: dict[str, Any], service: TerseService
) -> dict[str, Any]:
    if op != "filter":
        return make_error(request_id, "unsupported_op")
    try:
        reply = service.filter_tool_output(payload)
    except Exception:  # noqa: BLE001 - never leak exception text on the wire
        return make_error(request_id, "internal_error")
    if reply.get("action") != "transform":
        return make_pass(request_id)
    if not _verified_transform(service, payload, reply):
        return make_pass(request_id)
    return make_transform(request_id, str(reply["output"]), str(reply["recover_ref"]))


def run_worker(
    workspace: PurePath,
    *,
    stdin_fd: int,
    stdout_fd: int,
    stderr_fd: int,
    idle_timeout_s: float = IDLE_TIMEOUT_S,
) -> int:
    """Serve the NDJSON v1 protocol until shutdown, idle expiry or EOF."""
    diagnostics = _Diagnostics(stderr_fd)
    try:
        root = Path(workspace).resolve(strict=True)
        if not root.is_dir():
            return 1
        guard = _WorkspaceGuard(root)
        service = _service(root)
    except Exception:  # noqa: BLE001 - startup failure retires the connection
        diagnostics.note("startup_failed")
        return 1

    splitter = FrameSplitter()
    try:
        _write_all(stdout_fd, encode_frame(make_ready()))
    except OSError:
        return 0

    try:
        while True:
            chunk = _read_with_deadline(stdin_fd, time.monotonic() + idle_timeout_s)
            if chunk is None:
                return 0  # idle expiry closes the worker
            if not chunk:
                try:
                    splitter.finish()
                except ProtocolError as exc:
                    diagnostics.note(exc.code)
                    return 1
                return 0
            result = splitter.feed(chunk)
            for raw in result.frames:
                try:
                    frame = parse_frame(raw)
                except ProtocolError as exc:
                    diagnostics.note(exc.code)
                    return 1
                try:
                    kind, message = validate_inbound(frame)
                except ProtocolError as exc:
                    # Attributable failure: answer that ID, keep the worker.
                    request_id = frame.get("id")
                    if isinstance(request_id, str) and request_id:
                        _write_all(stdout_fd, encode_frame(make_error(request_id, exc.code)))
                        continue
                    diagnostics.note(exc.code)
                    return 1
                if kind == "shutdown":
                    assert isinstance(message, str)
                    _write_all(stdout_fd, encode_frame(make_bye(message)))
                    return 0
                assert not isinstance(message, str)
                try:
                    guard.check()
                except _Retire as exc:
                    diagnostics.note(exc.code)
                    _write_all(
                        stdout_fd, encode_frame(make_error(message.request_id, "internal_error"))
                    )
                    return 1
                reply = _handle_request(
                    message.request_id, message.op, dict(message.payload), service
                )
                _write_all(stdout_fd, encode_frame(reply))
            if result.error is not None:
                diagnostics.note(result.error)
                return 1
    except BrokenPipeError:
        return 0
    except OSError as exc:
        if exc.errno not in (errno.EPIPE, errno.EBADF):
            diagnostics.note("io_error")
        return 0
