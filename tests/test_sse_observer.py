"""SSE usage observation: bounded state, terminal evidence, usage capture."""

from __future__ import annotations

from terse.interceptor import SseUsageObserver


def test_oversized_line_does_not_hide_later_terminal_event() -> None:
    observer = SseUsageObserver(max_line_bytes=64)
    observer.feed(b"data: " + b"x" * 200)  # partial line beyond the bound, no LF yet
    observer.feed(b"\n")  # ends the discarded line
    observer.feed(
        b'data: {"choices":[{"finish_reason":"stop"}],'
        b'"usage":{"prompt_tokens":3,"completion_tokens":4}}\n'
    )
    observer.finish()
    assert observer.complete is True
    assert observer.usage == {"prompt_tokens": 3, "completion_tokens": 4}


def test_responses_incomplete_is_terminal_and_keeps_usage() -> None:
    observer = SseUsageObserver(protocol="responses")
    observer.feed(
        b'data: {"type":"response.incomplete","response":{"id":"r1",'
        b'"usage":{"input_tokens":5,"output_tokens":6}}}\n'
    )
    observer.finish()
    assert observer.complete is True
    assert observer.usage == {"input_tokens": 5, "output_tokens": 6}


def test_chat_stream_without_terminal_signal_is_not_complete() -> None:
    observer = SseUsageObserver()
    observer.feed(b'data: {"choices":[{"delta":{"content":"hi"}}]}\n')
    observer.finish()
    assert observer.complete is False
