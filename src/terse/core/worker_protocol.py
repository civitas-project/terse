"""Pure NDJSON v1 worker protocol: framing, validation and encoding.

The worker protocol is private to the pipe between the OpenCode bridge and
the Python child process. This module owns the wire contract only: no pipes,
processes, clocks or filesystem. The outer adapter (``terse.worker``) owns
resource lifetime and deadlines.

Every frame is one UTF-8 JSON object followed by LF. Frames are bounded and
strictly validated: no BOM, blank frames, duplicate keys, invalid Unicode,
non-finite numbers, trailing data or unbounded nesting.
"""

from __future__ import annotations

import json
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import Any

PROTOCOL_VERSION = 1

# Limits are enforced on encoded UTF-8 bytes, after JSON escaping.
MAX_FRAME_BYTES = 8 * 1024 * 1024
MAX_QUEUED_JOBS = 16
MAX_QUEUED_BYTES = 16 * 1024 * 1024
MAX_NESTING = 32
IDLE_TIMEOUT_S = 60.0

# Bounded, attributable error codes. Exception text and raw content never
# travel on the wire.
ERROR_CODES = frozenset(
    {
        "bad_request",
        "unsupported_op",
        "unknown_type",
        "invalid_version",
        "frame_too_large",
        "malformed_json",
        "duplicate_key",
        "invalid_utf8",
        "invalid_unicode",
        "non_finite_number",
        "nesting_too_deep",
        "not_an_object",
        "blank_frame",
        "bom",
        "eof_within_frame",
        "queue_full",
        "internal_error",
        "bad_response",
        "late_response",
    }
)

_REF_PATTERN = re.compile(r"^blob:[0-9a-f]{64}$")


class ProtocolError(Exception):
    """A bounded protocol violation; ``code`` is safe to put on the wire."""

    def __init__(self, code: str) -> None:
        self.code = code if code in ERROR_CODES else "internal_error"
        super().__init__(self.code)


# -- JSON-level validation ---------------------------------------------------


def _pairs_hook(pairs: list[tuple[str, Any]]) -> dict[str, Any]:
    seen: dict[str, Any] = {}
    for key, value in pairs:
        if key in seen:
            raise ProtocolError("duplicate_key")
        seen[key] = value
    return seen


def _reject_constant(_name: str) -> Any:
    raise ProtocolError("non_finite_number")


def _unicode_ok(value: object) -> bool:
    if isinstance(value, str):
        try:
            value.encode("utf-8", "strict")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, Mapping):
        return all(_unicode_ok(k) and _unicode_ok(v) for k, v in value.items())
    if isinstance(value, (list, tuple)):
        return all(_unicode_ok(item) for item in value)
    return True


def _depth_ok(value: object, depth: int = 1) -> bool:
    if depth > MAX_NESTING:
        return False
    if isinstance(value, Mapping):
        return all(_depth_ok(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_depth_ok(item, depth + 1) for item in value)
    return True


def parse_frame(line: bytes) -> dict[str, Any]:
    """Parse one frame (LF already removed). Raises ProtocolError."""
    if line.endswith(b"\r"):
        line = line[:-1]
    if not line:
        raise ProtocolError("blank_frame")
    if line.startswith(b"\xef\xbb\xbf"):
        raise ProtocolError("bom")
    try:
        text = line.decode("utf-8", "strict")
    except UnicodeDecodeError:
        raise ProtocolError("invalid_utf8") from None
    try:
        value = json.loads(text, object_pairs_hook=_pairs_hook, parse_constant=_reject_constant)
    except ProtocolError:
        raise
    except (json.JSONDecodeError, UnicodeDecodeError):
        raise ProtocolError("malformed_json") from None
    if not isinstance(value, dict):
        raise ProtocolError("not_an_object")
    # The depth bound must run before any unbounded recursive walk
    # (_unicode_ok): a deeply nested frame is rejected, never a RecursionError.
    if not _depth_ok(value):
        raise ProtocolError("nesting_too_deep")
    if not _unicode_ok(value):
        raise ProtocolError("invalid_unicode")
    return value


def encode_frame(frame: Mapping[str, Any]) -> bytes:
    """Serialize one frame; never emits a frame above the size bound."""
    try:
        data = json.dumps(frame, ensure_ascii=False, separators=(",", ":"), allow_nan=False).encode(
            "utf-8"
        )
    except (TypeError, ValueError):
        raise ProtocolError("internal_error") from None
    if len(data) > MAX_FRAME_BYTES:
        raise ProtocolError("frame_too_large")
    return data + b"\n"


# -- Incremental byte framing --------------------------------------------------


@dataclass(frozen=True)
class FeedResult:
    frames: tuple[bytes, ...]
    error: str | None = None


@dataclass
class FrameSplitter:
    """Incrementally split a byte stream into LF-delimited frames.

    The buffer never exceeds the per-frame bound: an oversized line is
    reported as soon as it is observed, with or without its LF. Scanning
    resumes where the previous feed stopped, so small reads stay linear.
    """

    buffer: bytearray = field(default_factory=bytearray)
    _scan: int = 0

    def feed(self, chunk: bytes) -> FeedResult:
        self.buffer.extend(chunk)
        frames: list[bytes] = []
        cursor = 0
        scan = self._scan
        while True:
            index = self.buffer.find(b"\n", scan)
            if index < 0:
                scan = len(self.buffer)
                break
            frame = bytes(self.buffer[cursor:index])
            cursor = index + 1
            scan = cursor
            if len(frame) > MAX_FRAME_BYTES:
                del self.buffer[:cursor]
                self._scan = 0
                return FeedResult(tuple(frames), "frame_too_large")
            frames.append(frame)
        if cursor:
            del self.buffer[:cursor]
            scan -= cursor
        self._scan = scan
        if len(self.buffer) > MAX_FRAME_BYTES:
            return FeedResult(tuple(frames), "frame_too_large")
        return FeedResult(tuple(frames))

    def finish(self) -> None:
        """EOF is clean only between frames."""
        if self.buffer:
            raise ProtocolError("eof_within_frame")


# -- Message validation -------------------------------------------------------


@dataclass(frozen=True)
class WorkerRequest:
    request_id: str
    op: str
    payload: Mapping[str, Any]


def _require_exact_fields(frame: Mapping[str, Any], allowed: frozenset[str]) -> None:
    if set(frame) != allowed:
        raise ProtocolError("bad_request")


def _request_id(frame: Mapping[str, Any]) -> str:
    request_id = frame.get("id")
    if not isinstance(request_id, str) or not request_id:
        raise ProtocolError("bad_request")
    return request_id


def _check_version(frame: Mapping[str, Any]) -> None:
    version = frame.get("v")
    if isinstance(version, bool) or version != PROTOCOL_VERSION:
        raise ProtocolError("invalid_version")


_FILTER_PAYLOAD_KEYS = frozenset(
    {
        "tool",
        "command",
        "output",
        "status",
        "exit_code",
        "signal",
        "attempt_id",
        "truncated",
        "query_terms",
        "neutral",
        "min_bytes",
        "snapshot_original",
        "adaptive",
    }
)


def validate_filter_payload(payload: Mapping[str, Any]) -> dict[str, Any]:
    """Strict payload validation shared with the one-shot filter service."""
    unknown = set(payload) - _FILTER_PAYLOAD_KEYS
    if unknown:
        # Includes any per-message "workspace": the workspace is bound once at
        # worker startup and can never be overridden per message.
        raise ProtocolError("bad_request")

    def string(key: str) -> None:
        if key in payload and not isinstance(payload[key], str):
            raise ProtocolError("bad_request")

    def integer(key: str) -> None:
        value = payload.get(key)
        if key in payload and (isinstance(value, bool) or not isinstance(value, int)):
            raise ProtocolError("bad_request")

    def boolean(key: str) -> None:
        if key in payload and not isinstance(payload[key], bool):
            raise ProtocolError("bad_request")

    for key in ("tool", "command", "output", "status", "attempt_id"):
        string(key)
    for key in ("exit_code", "signal", "min_bytes"):
        integer(key)
    for key in ("truncated", "neutral", "snapshot_original", "adaptive"):
        boolean(key)
    terms = payload.get("query_terms")
    if "query_terms" in payload and (
        not isinstance(terms, list) or not all(isinstance(t, str) for t in terms)
    ):
        raise ProtocolError("bad_request")
    return dict(payload)


def validate_inbound(frame: Mapping[str, Any]) -> tuple[str, WorkerRequest | str]:
    """Validate a bridge→worker frame.

    Returns ``("request", WorkerRequest)`` or ``("shutdown", request_id)``.
    """
    _check_version(frame)
    frame_type = frame.get("type")
    if frame_type == "request":
        _require_exact_fields(frame, frozenset({"v", "type", "id", "op", "payload"}))
        request_id = _request_id(frame)
        op = frame.get("op")
        payload = frame.get("payload")
        if not isinstance(op, str) or not op:
            raise ProtocolError("bad_request")
        if not isinstance(payload, Mapping):
            raise ProtocolError("bad_request")
        if op == "filter":
            validate_filter_payload(payload)
        return ("request", WorkerRequest(request_id, op, payload))
    if frame_type == "shutdown":
        _require_exact_fields(frame, frozenset({"v", "type", "id"}))
        return ("shutdown", _request_id(frame))
    raise ProtocolError("unknown_type")


def validate_response(frame: Mapping[str, Any], expected_id: str) -> dict[str, Any]:
    """Validate a worker→bridge reply against the pending request id."""
    _check_version(frame)
    if frame.get("type") != "response" or set(frame) - {
        "v",
        "type",
        "id",
        "action",
        "output",
        "recover_ref",
        "error",
    }:
        raise ProtocolError("bad_response")
    request_id = frame.get("id")
    if not isinstance(request_id, str) or not request_id:
        raise ProtocolError("bad_response")
    if request_id != expected_id:
        raise ProtocolError("late_response")
    action = frame.get("action")
    if action == "pass":
        if set(frame) != {"v", "type", "id", "action"}:
            raise ProtocolError("bad_response")
    elif action == "transform":
        if set(frame) != {"v", "type", "id", "action", "output", "recover_ref"}:
            raise ProtocolError("bad_response")
        output = frame.get("output")
        recover_ref = frame.get("recover_ref")
        if not isinstance(output, str) or not output:
            raise ProtocolError("bad_response")
        if not isinstance(recover_ref, str) or not _REF_PATTERN.match(recover_ref):
            raise ProtocolError("bad_response")
        if recover_ref not in output:
            # The rendered output must keep the recovery marker for the handle.
            raise ProtocolError("bad_response")
    elif action == "error":
        if set(frame) != {"v", "type", "id", "action", "error"}:
            raise ProtocolError("bad_response")
        if frame.get("error") not in ERROR_CODES:
            raise ProtocolError("bad_response")
    else:
        raise ProtocolError("bad_response")
    return dict(frame)


# -- Outbound constructors ----------------------------------------------------


def make_ready() -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "ready"}


def make_bye(request_id: str) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "bye", "id": request_id}


def make_pass(request_id: str) -> dict[str, Any]:
    return {"v": PROTOCOL_VERSION, "type": "response", "id": request_id, "action": "pass"}


def make_transform(request_id: str, output: str, recover_ref: str) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": request_id,
        "action": "transform",
        "output": output,
        "recover_ref": recover_ref,
    }


def make_error(request_id: str, code: str) -> dict[str, Any]:
    return {
        "v": PROTOCOL_VERSION,
        "type": "response",
        "id": request_id,
        "action": "error",
        "error": code if code in ERROR_CODES else "internal_error",
    }
