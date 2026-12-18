"""NDJSON v1 worker protocol contract, driven by shared wire fixtures."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from terse.core.worker_protocol import (
    ERROR_CODES,
    MAX_FRAME_BYTES,
    FrameSplitter,
    ProtocolError,
    encode_frame,
    make_bye,
    make_error,
    make_pass,
    make_ready,
    make_transform,
    parse_frame,
    validate_filter_payload,
    validate_inbound,
    validate_response,
)

FIXTURES = Path(__file__).parent / "fixtures" / "worker_wire" / "wire_cases.json"
MANIFEST: dict[str, Any] = json.loads(FIXTURES.read_text(encoding="utf-8"))


def _chunk_bytes(chunk: str | dict[str, str]) -> bytes:
    if isinstance(chunk, dict):
        return bytes.fromhex(chunk["hex"])
    return chunk.encode("utf-8")


def _feed_case(case: dict[str, Any]) -> tuple[list[dict[str, Any]], str | None]:
    splitter = FrameSplitter()
    raw: list[bytes] = []
    error: str | None = None
    if case.get("special") == "oversized_without_lf":
        result = splitter.feed(b"{" + b"x" * MAX_FRAME_BYTES)
        return [], result.error
    for chunk in case["chunks"]:
        result = splitter.feed(_chunk_bytes(chunk))
        raw.extend(result.frames)
        if result.error is not None:
            error = result.error
            break
    if error is None and case.get("eof"):
        try:
            splitter.finish()
        except ProtocolError as exc:
            error = exc.code
    frames: list[dict[str, Any]] = []
    for frame in raw:
        if error is not None:
            break
        try:
            frames.append(parse_frame(frame))
        except ProtocolError as exc:
            error = exc.code
    return frames, error


@pytest.mark.parametrize("case", MANIFEST["stream_cases"], ids=lambda c: c["name"])
def test_stream_fixture(case: dict[str, Any]) -> None:
    frames, error = _feed_case(case)
    assert frames == case["frames"]
    assert error == case["error"]


@pytest.mark.parametrize("case", MANIFEST["reply_cases"], ids=lambda c: c["name"])
def test_reply_fixture(case: dict[str, Any]) -> None:
    if case["ok"]:
        assert validate_response(case["frame"], case["expected_id"]) == case["frame"]
    else:
        with pytest.raises(ProtocolError) as excinfo:
            validate_response(case["frame"], case["expected_id"])
        assert excinfo.value.code == case["error"]


@pytest.mark.parametrize("case", MANIFEST["inbound_cases"], ids=lambda c: c["name"])
def test_inbound_fixture(case: dict[str, Any]) -> None:
    if case["error"] is not None:
        with pytest.raises(ProtocolError) as excinfo:
            validate_inbound(case["frame"])
        assert excinfo.value.code == case["error"]
        return
    kind, message = validate_inbound(case["frame"])
    assert kind == case["message_kind"]
    if kind == "request":
        assert message.op == case["op"]
        validate_filter_payload(message.payload)


def test_splitter_buffer_never_exceeds_bound() -> None:
    splitter = FrameSplitter()
    splitter.feed(b"x" * (MAX_FRAME_BYTES // 2))
    splitter.feed(b"x" * (MAX_FRAME_BYTES // 2))
    assert len(splitter.buffer) <= MAX_FRAME_BYTES
    result = splitter.feed(b"x")
    assert result.error == "frame_too_large"
    assert len(splitter.buffer) <= MAX_FRAME_BYTES + 1


def test_splitter_resumes_scanning_instead_of_rescanning_the_prefix() -> None:
    class CountingBuffer(bytearray):
        def __init__(self) -> None:
            super().__init__()
            self.scanned = 0

        def find(self, sub: bytes, start: int = 0, end: int | None = None) -> int:
            stop = len(self) if end is None else end
            index = super().find(sub, start, stop)
            self.scanned += (stop - start) if index < 0 else (index - start)
            return index

    splitter = FrameSplitter()
    splitter.buffer = CountingBuffer()
    for _ in range(200):
        splitter.feed(b"x" * 1000)
    total = 200 * 1000
    # Each byte is examined once: linear, not a rescan of the whole prefix.
    assert splitter.buffer.scanned <= 2 * total


def test_parse_frame_rejects_extreme_nesting_without_recursion_error() -> None:
    line = b'{"v": 1, "pad": ' + b"[" * 5000 + b"]" * 5000 + b"}"
    with pytest.raises(ProtocolError) as excinfo:
        parse_frame(line)
    assert excinfo.value.code == "nesting_too_deep"


def test_encode_frame_is_bounded() -> None:
    assert encode_frame(make_ready()) == b'{"v":1,"type":"ready"}\n'
    with pytest.raises(ProtocolError):
        encode_frame({"v": 1, "pad": "x" * MAX_FRAME_BYTES})


def test_outbound_constructors_validate() -> None:
    ref = "blob:" + "a" * 64
    output = f"terse-filtered: x\n[exact original retained: ref={ref}]"
    assert validate_response(make_pass("g1-1"), "g1-1")["action"] == "pass"
    assert validate_response(make_transform("g1-1", output, ref), "g1-1")["action"] == "transform"
    assert validate_response(make_error("g1-1", "internal_error"), "g1-1")["action"] == "error"
    assert make_bye("g1-2") == {"v": 1, "type": "bye", "id": "g1-2"}


def test_error_codes_are_bounded_strings() -> None:
    assert all(isinstance(code, str) and code for code in ERROR_CODES)
    assert "internal_error" in ERROR_CODES
