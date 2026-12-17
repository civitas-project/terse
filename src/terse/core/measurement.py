"""Capability-aware measurement contracts for proxy and benchmark evidence.

Four measurement classes stay distinct and are never substituted for one
another: exact serialized bytes, estimated tokens, harness-reported usage and
provider-reported usage. Missing values stay ``None`` (unavailable), never
zero. An interceptor that only observes API responses cannot establish
hidden provider-side consumption, so provider-reported usage is not verified
complete task-level accounting.

Provider usage is kept as explicitly named numeric components only. Arbitrary
provider payloads are never retained, and contradictory or malformed
quantities never become a valid total.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum


class MeasurementClass(StrEnum):
    EXACT_BYTES = "exact_serialized_bytes"
    ESTIMATED_TOKENS = "estimated_tokens"
    HARNESS_REPORTED = "harness_reported_tokens"
    PROVIDER_REPORTED = "provider_reported_usage"
    UNAVAILABLE = "unavailable"


class UsageDiagnosis(StrEnum):
    """Why a provider usage record can or cannot produce a total."""

    CONSISTENT = "consistent"
    PARTIAL = "partial"
    CONTRADICTED = "contradicted"
    MALFORMED = "malformed"
    UNVERIFIED = "unverified_semantics"
    MISSING = "missing"


def exact_bytes(data: bytes | str) -> int:
    """Exact serialized byte count of the payload as observed at this boundary."""
    return len(data if isinstance(data, bytes) else data.encode("utf-8"))


def estimate_tokens(byte_count: int) -> int:
    """Documented bytes/4 estimate; never presented as an actual token count."""
    if byte_count < 0:
        raise ValueError("byte_count must be >= 0")
    return (byte_count + 3) // 4


def _quantity(value: object) -> tuple[int | None, bool]:
    """(accepted value, malformed). Absent is (None, False); invalid is (None, True)."""
    if value is None:
        return None, False
    if isinstance(value, bool) or not isinstance(value, int) or value < 0:
        return None, True
    return value, False


def _mapping_or_none(value: object) -> Mapping[str, object] | None:
    return value if isinstance(value, Mapping) else None


@dataclass(frozen=True)
class ProviderUsage:
    """Provider-reported usage with explicit components and diagnosis.

    Components absent from the provider payload stay ``None``. Subset flags
    are ``True`` only when the provider's semantics are established,
    ``False`` for genuinely disjoint categories, and ``None`` when unknown.
    """

    provider: str
    request_id: str
    attempt_id: str
    input_tokens: int | None = None
    output_tokens: int | None = None
    total_tokens: int | None = None
    cached_input_tokens: int | None = None
    cache_write_input_tokens: int | None = None
    reasoning_tokens: int | None = None
    cached_subset_of_input: bool | None = None
    reasoning_subset_of_output: bool | None = None
    diagnosis: UsageDiagnosis = UsageDiagnosis.MISSING

    def _components_combine(self) -> bool:
        return (
            self.input_tokens is not None
            and self.output_tokens is not None
            and self.cached_subset_of_input is not None
            and self.reasoning_subset_of_output is not None
        )

    def total_provenance(self) -> str:
        if self.diagnosis in (
            UsageDiagnosis.MALFORMED,
            UsageDiagnosis.CONTRADICTED,
            UsageDiagnosis.MISSING,
        ):
            return "unavailable"
        if self._components_combine():
            return "derived_components"
        if self.total_tokens is not None:
            return "provider_supplied"
        return "unavailable"

    def single_count_total(self) -> int | None:
        """One counted total, or None when the measurement is not usable.

        Subset components are breakdowns and are never added again. A
        contradictory or malformed record never becomes a total.
        """
        if self.diagnosis in (
            UsageDiagnosis.MALFORMED,
            UsageDiagnosis.CONTRADICTED,
            UsageDiagnosis.MISSING,
        ):
            return None
        if self._components_combine():
            total = self.input_tokens + self.output_tokens  # type: ignore[operator]
            if not self.cached_subset_of_input and self.cached_input_tokens is not None:
                total += self.cached_input_tokens
            if not self.reasoning_subset_of_output and self.reasoning_tokens is not None:
                total += self.reasoning_tokens
            return total
        return self.total_tokens

    def to_dict(self) -> dict[str, object]:
        return {
            "provider": self.provider,
            "request_id": self.request_id,
            "attempt_id": self.attempt_id,
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "total_tokens": self.total_tokens,
            "cached_input_tokens": self.cached_input_tokens,
            "cache_write_input_tokens": self.cache_write_input_tokens,
            "reasoning_tokens": self.reasoning_tokens,
            "cached_subset_of_input": self.cached_subset_of_input,
            "reasoning_subset_of_output": self.reasoning_subset_of_output,
            "diagnosis": self.diagnosis.value,
            "single_count_total": self.single_count_total(),
            "total_provenance": self.total_provenance(),
            "provenance": MeasurementClass.PROVIDER_REPORTED.value,
        }


def _contradicted(
    *,
    input_tokens: int | None,
    output_tokens: int | None,
    total_tokens: int | None,
    cached_input_tokens: int | None,
    reasoning_tokens: int | None,
    cached_subset_of_input: bool | None,
    reasoning_subset_of_output: bool | None,
) -> bool:
    if (
        cached_subset_of_input is True
        and cached_input_tokens is not None
        and input_tokens is not None
        and cached_input_tokens > input_tokens
    ):
        return True
    if (
        reasoning_subset_of_output is True
        and reasoning_tokens is not None
        and output_tokens is not None
        and reasoning_tokens > output_tokens
    ):
        return True
    if total_tokens is not None:
        if input_tokens is not None and total_tokens < input_tokens:
            return True
        if output_tokens is not None and total_tokens < output_tokens:
            return True
        if (
            input_tokens is not None
            and output_tokens is not None
            and cached_subset_of_input is not None
            and reasoning_subset_of_output is not None
        ):
            expected = input_tokens + output_tokens
            if not cached_subset_of_input and cached_input_tokens is not None:
                expected += cached_input_tokens
            if not reasoning_subset_of_output and reasoning_tokens is not None:
                expected += reasoning_tokens
            if total_tokens != expected:
                return True
    return False


def openai_provider_usage(
    usage: Mapping[str, object] | None,
    *,
    provider: str,
    request_id: str,
    attempt_id: str,
    semantics: str = "unknown",
) -> ProviderUsage | None:
    """Normalize an OpenAI-compatible ``usage`` object; absent stays absent.

    ``semantics`` defaults to ``unknown``: an OpenAI-compatible transport
    does not establish that cached input is part of the prompt or that
    reasoning is part of the completion. ``openai_chat`` is passed only when
    version-specific evidence establishes those subset relationships.
    Unknown semantics keep the flags explicit and never combine components
    into a derived total; an explicitly reported total is preserved.

    Returns ``None`` when nothing recognized was reported, so the caller
    records ``unavailable`` instead of a zero-token event.
    """
    if usage is None:
        return None
    problems = 0

    def quantity(value: object) -> int | None:
        nonlocal problems
        parsed, malformed = _quantity(value)
        if malformed:
            problems += 1
        return parsed

    input_tokens = quantity(usage.get("prompt_tokens"))
    output_tokens = quantity(usage.get("completion_tokens"))
    total_tokens = quantity(usage.get("total_tokens"))
    prompt_details = _mapping_or_none(usage.get("prompt_tokens_details"))
    completion_details = _mapping_or_none(usage.get("completion_tokens_details"))
    cached = quantity(prompt_details.get("cached_tokens")) if prompt_details else None
    if cached is None and "cached_tokens" in usage:
        cached = quantity(usage.get("cached_tokens"))
    cache_write = quantity(prompt_details.get("cache_write_tokens")) if prompt_details else None
    reasoning = quantity(completion_details.get("reasoning_tokens")) if completion_details else None
    if reasoning is None and "reasoning_tokens" in usage:
        reasoning = quantity(usage.get("reasoning_tokens"))

    recognized = any(
        value is not None
        for value in (
            input_tokens,
            output_tokens,
            total_tokens,
            cached,
            cache_write,
            reasoning,
        )
    )
    if not recognized and problems == 0:
        return None

    established = semantics == "openai_chat"
    cached_subset = True if established else None
    reasoning_subset = True if established else None
    if problems:
        diagnosis = UsageDiagnosis.MALFORMED
    elif _contradicted(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
    ):
        diagnosis = UsageDiagnosis.CONTRADICTED
    elif not established:
        diagnosis = UsageDiagnosis.UNVERIFIED
    elif input_tokens is None or output_tokens is None:
        diagnosis = UsageDiagnosis.PARTIAL
    else:
        diagnosis = UsageDiagnosis.CONSISTENT
    return ProviderUsage(
        provider=provider,
        request_id=request_id,
        attempt_id=attempt_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        cache_write_input_tokens=cache_write,
        reasoning_tokens=reasoning,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
        diagnosis=diagnosis,
    )


def responses_provider_usage(
    usage: Mapping[str, object] | None,
    *,
    provider: str,
    request_id: str,
    attempt_id: str,
    semantics: str = "unknown",
) -> ProviderUsage | None:
    """Normalize an OpenAI Responses API ``usage`` object; absent stays absent."""
    if usage is None:
        return None
    problems = 0

    def quantity(value: object) -> int | None:
        nonlocal problems
        parsed, malformed = _quantity(value)
        if malformed:
            problems += 1
        return parsed

    input_tokens = quantity(usage.get("input_tokens"))
    output_tokens = quantity(usage.get("output_tokens"))
    total_tokens = quantity(usage.get("total_tokens"))
    input_details = _mapping_or_none(usage.get("input_tokens_details"))
    output_details = _mapping_or_none(usage.get("output_tokens_details"))
    cached = quantity(input_details.get("cached_tokens")) if input_details else None
    reasoning = quantity(output_details.get("reasoning_tokens")) if output_details else None

    recognized = any(
        value is not None
        for value in (input_tokens, output_tokens, total_tokens, cached, reasoning)
    )
    if not recognized and problems == 0:
        return None

    established = semantics in ("openai_chat", "openai_responses")
    cached_subset = True if established else None
    reasoning_subset = True if established else None
    if problems:
        diagnosis = UsageDiagnosis.MALFORMED
    elif _contradicted(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=reasoning,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
    ):
        diagnosis = UsageDiagnosis.CONTRADICTED
    elif not established:
        diagnosis = UsageDiagnosis.UNVERIFIED
    elif input_tokens is None or output_tokens is None:
        diagnosis = UsageDiagnosis.PARTIAL
    else:
        diagnosis = UsageDiagnosis.CONSISTENT
    return ProviderUsage(
        provider=provider,
        request_id=request_id,
        attempt_id=attempt_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        cache_write_input_tokens=None,
        reasoning_tokens=reasoning,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
        diagnosis=diagnosis,
    )


def anthropic_provider_usage(
    usage: Mapping[str, object] | None,
    *,
    provider: str,
    request_id: str,
    attempt_id: str,
    semantics: str = "unknown",
) -> ProviderUsage | None:
    """Normalize an Anthropic Messages API ``usage`` object; absent stays absent."""
    if usage is None:
        return None
    problems = 0

    def quantity(value: object) -> int | None:
        nonlocal problems
        parsed, malformed = _quantity(value)
        if malformed:
            problems += 1
        return parsed

    input_tokens = quantity(usage.get("input_tokens"))
    output_tokens = quantity(usage.get("output_tokens"))
    cached = quantity(usage.get("cache_read_input_tokens"))
    cache_write = quantity(usage.get("cache_creation_input_tokens"))
    total_tokens = quantity(usage.get("total_tokens"))

    recognized = any(
        value is not None
        for value in (input_tokens, output_tokens, total_tokens, cached, cache_write)
    )
    if not recognized and problems == 0:
        return None

    established = semantics == "anthropic_messages"
    # Anthropic cache_read_input_tokens is disjoint from input_tokens when verified.
    cached_subset = False if established else None
    reasoning_subset = True if established else None
    if problems:
        diagnosis = UsageDiagnosis.MALFORMED
    elif _contradicted(
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        reasoning_tokens=None,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
    ):
        diagnosis = UsageDiagnosis.CONTRADICTED
    elif not established:
        diagnosis = UsageDiagnosis.UNVERIFIED
    elif input_tokens is None or output_tokens is None:
        diagnosis = UsageDiagnosis.PARTIAL
    else:
        diagnosis = UsageDiagnosis.CONSISTENT
    return ProviderUsage(
        provider=provider,
        request_id=request_id,
        attempt_id=attempt_id,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        total_tokens=total_tokens,
        cached_input_tokens=cached,
        cache_write_input_tokens=cache_write,
        reasoning_tokens=None,
        cached_subset_of_input=cached_subset,
        reasoning_subset_of_output=reasoning_subset,
        diagnosis=diagnosis,
    )


def _parsed_json_object(body: bytes) -> Mapping[str, object] | None:
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, Mapping) else None


def usage_from_body(body: bytes) -> Mapping[str, object] | None:
    """Provider usage from a JSON response body, if the body reports one."""
    parsed = _parsed_json_object(body)
    if parsed is None:
        return None
    usage = parsed.get("usage")
    return usage if isinstance(usage, Mapping) else None


def usage_from_protocol_body(protocol: str, body: bytes) -> Mapping[str, object] | None:
    """Protocol-aware provider usage extraction from a JSON response body."""
    parsed = _parsed_json_object(body)
    if parsed is None:
        return None
    usage = parsed.get("usage")
    if isinstance(usage, Mapping):
        return usage
    if protocol == "responses":
        resp = _mapping_or_none(parsed.get("response"))
        if resp is not None:
            nested = resp.get("usage")
            return nested if isinstance(nested, Mapping) else None
    return None


@dataclass(frozen=True)
class InterceptionMeasurement:
    """What one intercepted request/response exchange actually observed.

    Byte counts and token estimates describe this boundary only. Provider
    usage is whatever the upstream response reported; ``None`` means
    unavailable. No field claims verified complete task-level consumption.
    """

    request_id: str
    attempt_id: str
    stream: bool
    request_bytes: int
    request_token_estimate: int
    original_request_bytes: int | None = None
    original_request_token_estimate: int | None = None
    response_bytes: int | None = None
    response_token_estimate: int | None = None
    status_code: int | None = None
    provider_usage: ProviderUsage | None = None
    optimized_messages: int = 0
    bypassed_messages: int = 0
    classification_ms: int | None = None
    optimization_ms: int | None = None
    upstream_latency_ms: int | None = None
    streaming_ms: int | None = None
    total_ms: int | None = None
    stream_outcome: str | None = None
    error: str | None = None
    accounting_scope: str = "interceptor_observed_request"
    protocol: str = "chat_completions"
    epoch_triggered: bool = False
    deferred_savings_tokens: int = 0
    schema_bytes_saved: int = 0
    grounding_injected: bool = False
    tools_pruned: int = 0
    system_bytes_saved: int = 0
    cache_breakpoints_added: int = 0
    stateful_delta_used: bool = False
    recorded_at: str = ""

    def to_dict(self) -> dict[str, object]:
        return {
            "schema_version": 1,
            "event": "interception_measurement",
            "recorded_at": self.recorded_at,
            "request_id": self.request_id,
            "attempt_id": self.attempt_id,
            "protocol": self.protocol,
            "stream": self.stream,
            "request_bytes": self.request_bytes,
            "request_token_estimate": self.request_token_estimate,
            "original_request_bytes": self.original_request_bytes,
            "original_request_token_estimate": self.original_request_token_estimate,
            "request_bytes_reduction": (
                self.original_request_bytes - self.request_bytes
                if self.original_request_bytes is not None
                else None
            ),
            "request_token_estimate_reduction": (
                self.original_request_token_estimate - self.request_token_estimate
                if self.original_request_token_estimate is not None
                else None
            ),
            "response_bytes": self.response_bytes,
            "response_token_estimate": self.response_token_estimate,
            "status_code": self.status_code,
            "provider_usage": self.provider_usage.to_dict() if self.provider_usage else None,
            "optimized_messages": self.optimized_messages,
            "bypassed_messages": self.bypassed_messages,
            "epoch_triggered": self.epoch_triggered,
            "deferred_savings_tokens": self.deferred_savings_tokens,
            "schema_bytes_saved": self.schema_bytes_saved,
            "grounding_injected": self.grounding_injected,
            "tools_pruned": self.tools_pruned,
            "system_bytes_saved": self.system_bytes_saved,
            "cache_breakpoints_added": self.cache_breakpoints_added,
            "stateful_delta_used": self.stateful_delta_used,
            "classification_ms": self.classification_ms,
            "optimization_ms": self.optimization_ms,
            "upstream_latency_ms": self.upstream_latency_ms,
            "streaming_ms": self.streaming_ms,
            "total_ms": self.total_ms,
            "stream_outcome": self.stream_outcome,
            "duration_ms": self.total_ms,
            "error": self.error,
            "accounting_scope": self.accounting_scope,
            "verified_task_level_consumption": False,
            "measurement_classes": {
                "request_bytes": MeasurementClass.EXACT_BYTES.value,
                "original_request_bytes": (
                    MeasurementClass.EXACT_BYTES.value
                    if self.original_request_bytes is not None
                    else MeasurementClass.UNAVAILABLE.value
                ),
                "response_bytes": (
                    MeasurementClass.EXACT_BYTES.value
                    if self.response_bytes is not None
                    else MeasurementClass.UNAVAILABLE.value
                ),
                "token_estimates": MeasurementClass.ESTIMATED_TOKENS.value,
                "provider_usage": (
                    MeasurementClass.PROVIDER_REPORTED.value
                    if self.provider_usage is not None
                    else MeasurementClass.UNAVAILABLE.value
                ),
                "harness_reported": MeasurementClass.UNAVAILABLE.value,
                "latency": "measured_monotonic_clock",
            },
        }
