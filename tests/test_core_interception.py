"""Pure policy and measurement contracts for request interception."""

from __future__ import annotations

import json

from terse.core.interception import (
    already_transformed,
    classify_chat_request,
    observable_execution_status,
    tool_origin_index,
    verify_optimized_request,
)
from terse.core.measurement import (
    InterceptionMeasurement,
    MeasurementClass,
    estimate_tokens,
    exact_bytes,
    openai_provider_usage,
    usage_from_body,
)
from terse.core.optimization import MARKER


def _payload(*messages: object, **extra: object) -> dict[str, object]:
    payload: dict[str, object] = {"model": "test", "messages": list(messages)}
    payload.update(extra)
    return payload


def test_classification_protects_everything_but_text_tool_results() -> None:
    payload = _payload(
        {"role": "system", "content": "policy"},
        {"role": "developer", "content": "constraint"},
        {"role": "user", "content": "task"},
        {"role": "assistant", "content": None, "tool_calls": []},
        {"role": "tool", "tool_call_id": "call_1", "content": "text result"},
        {"role": "tool", "tool_call_id": "call_2", "content": [{"type": "text", "text": "x"}]},
        {"role": "tool", "content": "no id"},
        {"role": "tool", "tool_call_id": "call_3", "content": ""},
    )
    result = classify_chat_request(payload)
    assert result.message_count == 8
    assert result.eligible == (4,)
    assert set(result.protected) == {0, 1, 2, 3, 5, 6, 7}
    assert "message[5]:tool_content_not_text" in result.unsupported
    assert "message[6]:tool_call_id_missing" in result.unsupported


def test_classification_reports_missing_messages() -> None:
    result = classify_chat_request({})
    assert result.message_count == 0
    assert result.eligible == ()
    assert result.unsupported == ("messages:missing_or_not_a_list",)


def test_tool_origin_index_reads_only_assistant_declarations() -> None:
    messages = [
        {
            "role": "assistant",
            "tool_calls": [
                {
                    "id": "call_1",
                    "type": "function",
                    "function": {"name": "shell", "arguments": '{"command": "pytest -q"}'},
                },
                {
                    "id": "call_2",
                    "type": "function",
                    "function": {"name": "read", "arguments": "not json"},
                },
            ],
        },
        {"role": "tool", "tool_call_id": "call_1", "content": "x"},
    ]
    origins = tool_origin_index(messages)
    assert origins["call_1"].function_name == "shell"
    assert origins["call_1"].command == "pytest -q"
    assert origins["call_2"].function_name == "read"
    assert origins["call_2"].command == ""


def test_execution_status_requires_explicit_evidence() -> None:
    success = observable_execution_status('{"exit_code": 0}')
    assert success is not None and success.status == "success"
    coded = observable_execution_status('{"exitCode": 2}')
    assert coded is not None and coded.exit_code == 2
    failed = observable_execution_status("traceback\n<exit_code>1</exit_code>")
    assert failed is not None and failed.status == "failure"
    assert observable_execution_status("plain successful-looking prose") is None
    assert observable_execution_status('{"exit_code": true}') is None


def test_double_transformation_guard_uses_shared_marker() -> None:
    assert already_transformed(f"{MARKER} tool=shell format=pytest")
    assert not already_transformed("tool=shell format=pytest")


def test_integrity_accepts_only_authorized_tool_content_change() -> None:
    before: dict[str, object] = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "policy"},
            {"role": "tool", "tool_call_id": "c1", "content": "original"},
        ],
    }
    after: dict[str, object] = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "policy"},
            {"role": "tool", "tool_call_id": "c1", "content": f"{MARKER} reduced"},
        ],
    }
    assert verify_optimized_request(before, after, frozenset({1})).ok

    tampered = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "changed"},
            {"role": "tool", "tool_call_id": "c1", "content": f"{MARKER} reduced"},
        ],
    }
    assert not verify_optimized_request(before, tampered, frozenset({1})).ok
    identity_changed = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "policy"},
            {"role": "tool", "tool_call_id": "c2", "content": f"{MARKER} reduced"},
        ],
    }
    assert not verify_optimized_request(before, identity_changed, frozenset({1})).ok
    unmarked = {
        "model": "m",
        "messages": [
            {"role": "system", "content": "policy"},
            {"role": "tool", "tool_call_id": "c1", "content": "reduced"},
        ],
    }
    assert not verify_optimized_request(before, unmarked, frozenset({1})).ok


def test_measurement_classes_are_exact_and_estimates_are_labeled() -> None:
    assert exact_bytes("é") == 2
    assert exact_bytes(b"\x00\x01") == 2
    assert estimate_tokens(5) == 2
    assert MeasurementClass.EXACT_BYTES.value == "exact_serialized_bytes"


def test_provider_usage_keeps_missing_components_missing() -> None:
    assert openai_provider_usage(None, provider="p", request_id="r", attempt_id="1") is None
    assert openai_provider_usage({}, provider="p", request_id="r", attempt_id="1") is None
    partial = openai_provider_usage(
        {"prompt_tokens": 10}, provider="p", request_id="r", attempt_id="1"
    )
    assert partial is not None
    assert partial.output_tokens is None
    assert partial.single_count_total() is None  # partial never becomes a total


def test_provider_usage_subset_semantics_never_double_counts() -> None:
    usage = openai_provider_usage(
        {
            "prompt_tokens": 100,
            "completion_tokens": 20,
            "total_tokens": 120,
            "prompt_tokens_details": {"cached_tokens": 60},
            "completion_tokens_details": {"reasoning_tokens": 5},
        },
        provider="upstream",
        request_id="req",
        attempt_id="1",
        semantics="openai_chat",
    )
    assert usage is not None
    assert usage.input_tokens == 100
    assert usage.output_tokens == 20
    assert usage.cached_input_tokens == 60
    assert usage.reasoning_tokens == 5
    assert usage.single_count_total() == 120
    assert usage.total_provenance() == "derived_components"
    payload = usage.to_dict()
    assert payload["provenance"] == MeasurementClass.PROVIDER_REPORTED.value
    assert payload["single_count_total"] == 120


def test_provider_usage_total_only_is_preserved() -> None:
    usage = openai_provider_usage({"total_tokens": 7}, provider="p", request_id="r", attempt_id="1")
    assert usage is not None
    assert usage.single_count_total() == 7


def test_usage_from_body_is_optional() -> None:
    assert usage_from_body(b'{"usage": {"prompt_tokens": 1}}') == {"prompt_tokens": 1}
    assert usage_from_body(b'{"choices": []}') is None
    assert usage_from_body(b"not json") is None


def test_interception_measurement_never_claims_task_level_consumption() -> None:
    record = InterceptionMeasurement(
        request_id="r",
        attempt_id="1",
        stream=False,
        request_bytes=10,
        request_token_estimate=3,
    )
    payload = record.to_dict()
    assert payload["verified_task_level_consumption"] is False
    classes = payload["measurement_classes"]
    assert isinstance(classes, dict)
    assert classes["provider_usage"] == MeasurementClass.UNAVAILABLE.value
    assert classes["request_bytes"] == MeasurementClass.EXACT_BYTES.value


# -- I03/I05 hardening -------------------------------------------------------
def test_provider_usage_rejects_negative_and_malformed_quantities() -> None:
    usage = openai_provider_usage(
        {"prompt_tokens": -1, "completion_tokens": "10", "total_tokens": 9},
        provider="p",
        request_id="r",
        attempt_id="1",
    )
    assert usage is not None
    assert usage.input_tokens is None
    assert usage.output_tokens is None
    assert usage.diagnosis == "malformed"
    assert usage.single_count_total() is None


def test_provider_usage_detects_total_contradiction() -> None:
    usage = openai_provider_usage(
        {"prompt_tokens": 10, "completion_tokens": 5, "total_tokens": 99},
        provider="p",
        request_id="r",
        attempt_id="1",
        semantics="openai_chat",
    )
    assert usage is not None
    assert usage.diagnosis == "contradicted"
    assert usage.single_count_total() is None


def test_provider_usage_detects_subset_contradictions() -> None:
    cache = openai_provider_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "prompt_tokens_details": {"cached_tokens": 11},
        },
        provider="p",
        request_id="r",
        attempt_id="1",
        semantics="openai_chat",
    )
    assert cache is not None and cache.diagnosis == "contradicted"
    reasoning = openai_provider_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 2,
            "completion_tokens_details": {"reasoning_tokens": 3},
        },
        provider="p",
        request_id="r",
        attempt_id="1",
        semantics="openai_chat",
    )
    assert reasoning is not None and reasoning.diagnosis == "contradicted"


def test_provider_usage_does_not_retain_arbitrary_payload() -> None:
    usage = openai_provider_usage(
        {
            "prompt_tokens": 3,
            "completion_tokens": 2,
            "total_tokens": 5,
            "secret_extra": "sk-live-123",
            "prompt": "hello",
        },
        provider="p",
        request_id="r",
        attempt_id="1",
    )
    assert usage is not None
    dumped = json.dumps(usage.to_dict())
    assert "sk-live-123" not in dumped
    assert "hello" not in dumped


def test_unknown_semantics_never_combine_components() -> None:
    usage = openai_provider_usage(
        {"prompt_tokens": 10, "completion_tokens": 5},
        provider="p",
        request_id="r",
        attempt_id="1",
        semantics="unknown",
    )
    assert usage is not None
    assert usage.cached_subset_of_input is None
    assert usage.reasoning_subset_of_output is None
    assert usage.single_count_total() is None


def test_contradiction_is_not_silently_normalized() -> None:
    usage = openai_provider_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "prompt_tokens_details": {"cached_tokens": 4},
        },
        provider="p",
        request_id="r",
        attempt_id="1",
        semantics="openai_chat",
    )
    assert usage is not None
    assert usage.diagnosis == "consistent"
    assert usage.single_count_total() == 15


def test_unverified_semantics_preserve_reported_total_without_deriving() -> None:
    usage = openai_provider_usage(
        {
            "prompt_tokens": 10,
            "completion_tokens": 5,
            "total_tokens": 15,
            "prompt_tokens_details": {"cached_tokens": 4},
            "completion_tokens_details": {"reasoning_tokens": 2},
        },
        provider="p",
        request_id="r",
        attempt_id="1",
    )
    assert usage is not None
    assert usage.diagnosis == "unverified_semantics"
    assert usage.cached_subset_of_input is None
    assert usage.reasoning_subset_of_output is None
    # The provider's explicit total is preserved; nothing is derived from
    # components whose subset relationships are unverified.
    assert usage.single_count_total() == 15
    assert usage.total_provenance() == "provider_supplied"
