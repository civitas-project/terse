"""Optional local request interceptor for OpenAI-compatible Chat Completions.

This is a bounded, explicitly configured API boundary between a compatible
harness and one authorized upstream endpoint. It is not a model router, a
credential manager, a replacement harness, a provider fallback system, a
mandatory daemon or a general-purpose network proxy:

- it binds locally by default and serves only the chat-completions paths;
- it forwards only to the single configured upstream URL, following no
  redirects and ignoring proxy environment variables;
- it preserves request/response status, streaming and error semantics and
  never retries implicitly;
- it never logs or persists credentials, prompts or tool text;
- optimization is off by default and, when enabled, reuses the existing
  deterministic tool-output filter with authorized exact recovery.

Observation-only mode still records capability-aware measurements: exact
serialized payload bytes, documented token estimates, and provider-reported
usage when the upstream actually reports it. Missing usage stays unavailable.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import contextvars
import hashlib
import ipaddress
import json
import logging
import os
import re
import sqlite3
import subprocess
import sys
import time
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import httpx2
import uvicorn
from starlette.applications import Starlette
from starlette.requests import ClientDisconnect, Request
from starlette.responses import Response, StreamingResponse
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from terse.application import TerseService
from terse.core.interception import (
    CompilationPolicy,
    SessionCompactionState,
    already_transformed,
    digest_matches,
    plan_compilation,
)
from terse.core.measurement import (
    InterceptionMeasurement,
    ProviderUsage,
    anthropic_provider_usage,
    estimate_tokens,
    exact_bytes,
    openai_provider_usage,
    responses_provider_usage,
    usage_from_protocol_body,
)
from terse.core.optimization import (
    BYPASS_MAX_BYTES,
    compact_aged_tool_result,
    compact_read_result,
    looks_sensitive,
    neutral_recovery_line,
    structural_fold_read_result,
)
from terse.core.protocols import (
    ProtocolKind,
    apply_active_patches,
    apply_anthropic_cache_control,
    apply_patches,
    apply_responses_stateful_delta,
    canonical_input_prefix_digest,
    compact_tool_schemas,
    decode_request,
    infer_protocol_from_url,
    prune_unused_tools,
    trim_system_for_pruned_tools,
    verify_active_request,
    verify_protocol_request,
)

LOG = logging.getLogger("terse.interceptor")
CURRENT_REQUEST_ID: contextvars.ContextVar[str | None] = contextvars.ContextVar(
    "terse_request_id", default=None
)

CHAT_COMPLETION_PATHS = frozenset({"/v1/chat/completions", "/chat/completions"})
RESPONSES_PATHS = frozenset({"/v1/responses", "/responses"})
MESSAGES_PATHS = frozenset({"/v1/messages", "/messages"})
PROTOCOL_PATHS: dict[ProtocolKind, frozenset[str]] = {
    "chat_completions": CHAT_COMPLETION_PATHS,
    "responses": RESPONSES_PATHS,
    "anthropic_messages": MESSAGES_PATHS,
}
SUPPORTED_PROTOCOLS = frozenset({"auto", "chat_completions", "responses", "anthropic_messages"})
MAX_TRACKED_SESSIONS = 256
MAX_PASS_SLOTS_PER_SESSION = 512
DEFAULT_MAX_CONCURRENT_REQUESTS = 64
RECOVERY_SURFACES = frozenset({"mcp", "cli"})
DEFAULT_MAX_REQUEST_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_RESPONSE_BYTES = 32 * 1024 * 1024
DEFAULT_MAX_SSE_LINE_BYTES = 1024 * 1024
_HOP_BY_HOP = frozenset(
    {
        "connection",
        "keep-alive",
        "proxy-authenticate",
        "proxy-authorization",
        "te",
        "trailers",
        "transfer-encoding",
        "upgrade",
    }
)
# Never forwarded from the client, never derived from the client request.
_REQUEST_DROP = _HOP_BY_HOP | {"host", "content-length", "accept-encoding"}
# Describe the wire framing httpx already decoded; forwarding them would lie.
_RESPONSE_DROP = _HOP_BY_HOP | {"content-length", "content-encoding"}


class ClientDisconnected(Exception):
    """The requesting client went away before an upstream reply arrived."""


class ResponseTooLarge(Exception):
    """The upstream response exceeded the configured observation bound."""


class IncompleteStream(Exception):
    """The upstream stream ended without protocol-appropriate completion evidence."""


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


@dataclass(frozen=True)
class InterceptorConfig:
    upstream_url: str
    host: str = "127.0.0.1"
    port: int = 8765
    workspace: Path | None = None
    optimize: bool = False
    recovery_surface: str | None = None
    record_path: Path | None = None
    record_decisions: bool = False
    timeout_seconds: float = 60.0
    stream_idle_timeout_seconds: float = 300.0
    max_request_bytes: int = DEFAULT_MAX_REQUEST_BYTES
    max_response_bytes: int = DEFAULT_MAX_RESPONSE_BYTES
    protocol: str = "auto"
    epoch_watermark_tokens: int = 6000
    active_context: bool = False
    grounding_budget_tokens: int = 1200
    prune_tools: bool = False
    trim_system_prompt: bool = False
    protocol_caching: bool = False
    stateful_responses: bool = False
    adaptive_rendering: bool = False
    max_concurrent_requests: int = DEFAULT_MAX_CONCURRENT_REQUESTS

    @property
    def resolved_protocol(self) -> ProtocolKind:
        if self.protocol == "auto":
            return infer_protocol_from_url(self.upstream_url)
        return self.protocol  # type: ignore[return-value]

    def __post_init__(self) -> None:
        parts = urlsplit(self.upstream_url)
        if parts.scheme not in ("http", "https"):
            raise ValueError("upstream URL must use http or https")
        if not parts.hostname:
            raise ValueError("upstream URL must name a host")
        if parts.username or parts.password:
            raise ValueError("upstream URL must not embed credentials")
        if parts.query or parts.fragment:
            raise ValueError("upstream URL must not carry a query or fragment")
        if not (0 <= self.port <= 65535):
            raise ValueError("port must be within 0..65535")
        if not _is_loopback(self.host):
            raise ValueError("only loopback binds are supported (127.0.0.0/8, ::1, localhost)")
        if self.timeout_seconds <= 0:
            raise ValueError("timeout must be positive")
        if self.stream_idle_timeout_seconds <= 0:
            raise ValueError("stream idle timeout must be positive")
        if self.max_request_bytes <= 0:
            raise ValueError("max_request_bytes must be positive")
        if self.max_response_bytes <= 0:
            raise ValueError("max_response_bytes must be positive")
        if self.protocol not in SUPPORTED_PROTOCOLS:
            raise ValueError(f"unsupported protocol: {self.protocol}")
        if self.epoch_watermark_tokens < 0:
            raise ValueError("epoch_watermark_tokens must be >= 0")
        if self.grounding_budget_tokens < 200:
            raise ValueError("grounding_budget_tokens must be >= 200")
        if self.recovery_surface is not None and self.recovery_surface not in RECOVERY_SURFACES:
            raise ValueError(f"unsupported recovery surface: {self.recovery_surface}")
        if self.max_concurrent_requests <= 0:
            raise ValueError("max_concurrent_requests must be positive")
        if self.optimize:
            if self.workspace is None:
                raise ValueError("optimization requires an authorized workspace")
            if not self.workspace.is_dir():
                raise ValueError(f"workspace is not a directory: {self.workspace}")
            if self.recovery_surface is None:
                raise ValueError(
                    "optimization requires an authorized recovery surface (mcp or cli)"
                )


@dataclass(frozen=True)
class _OptimizeOutcome:
    body: bytes
    optimized: int = 0
    bypassed: int = 0
    epoch_triggered: bool = False
    deferred_savings_tokens: int = 0
    schema_bytes_saved: int = 0
    grounding_injected: bool = False
    tools_pruned: int = 0
    system_bytes_saved: int = 0
    cache_breakpoints_added: int = 0
    stateful_delta_used: bool = False
    session_key: str = ""
    sent_input_count: int = 0
    sent_input_digest: str = ""


def _prune_session_state(
    state: SessionCompactionState | None, live_slot_ids: set[str] | frozenset[str]
) -> SessionCompactionState | None:
    """Drop committed entries the harness can never resend (sliding window)."""
    if state is None:
        return None
    kept = tuple(entry for entry in state.committed_slots if entry[0] in live_slot_ids)
    if len(kept) == len(state.committed_slots):
        return state
    return replace(state, committed_slots=kept)


def _response_id_from_body(protocol: ProtocolKind, body: bytes) -> str | None:
    if protocol != "responses":
        return None
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    if not isinstance(parsed, Mapping):
        return None
    resp = parsed.get("response")
    rid = resp.get("id") if isinstance(resp, Mapping) else parsed.get("id")
    return rid if isinstance(rid, str) and rid else None


def _error_body(message: str, *, error_type: str, code: str) -> dict[str, object]:
    return {"error": {"message": message, "type": error_type, "code": code}}


def _error_response(status_code: int, message: str, *, error_type: str, code: str) -> Response:
    return Response(
        json.dumps(_error_body(message, error_type=error_type, code=code)),
        status_code=status_code,
        media_type="application/json",
    )


def _upstream_request_headers(request: Request) -> list[tuple[str, str]]:
    headers: list[tuple[str, str]] = []
    for key, value in request.headers.items():
        if key.lower() in _REQUEST_DROP:
            continue
        headers.append((key, value))
    return headers


def _downstream_raw_headers(
    headers: httpx2.Headers, *, content_length: int | None
) -> list[tuple[bytes, bytes]]:
    """End-to-end headers with multiplicity preserved (no framing headers)."""
    raw: list[tuple[bytes, bytes]] = [
        (key.lower().encode("latin-1"), value.encode("latin-1"))
        for key, value in headers.multi_items()
        if key.lower() not in _RESPONSE_DROP
    ]
    if content_length is not None:
        raw.append((b"content-length", str(content_length).encode("ascii")))
    return raw


class SseUsageObserver:
    """Passive SSE reader: forwards every byte, remembers only provider usage.

    It never rewrites chunks and keeps bounded state. If a line exceeds the
    bound, observation stops and usage stays unavailable for that response.
    """

    def __init__(
        self,
        max_line_bytes: int = DEFAULT_MAX_SSE_LINE_BYTES,
        *,
        protocol: ProtocolKind = "chat_completions",
    ) -> None:
        self._buffer = b""
        self._max_line_bytes = max_line_bytes
        self._protocol: ProtocolKind = protocol
        self._usage: Mapping[str, object] | None = None
        self._anthropic_usage: dict[str, object] = {}
        self._response_id: str | None = None
        self._terminal = False
        self._dropped_lines = 0

    def feed(self, chunk: bytes) -> None:
        self._buffer += chunk
        while b"\n" in self._buffer:
            line, self._buffer = self._buffer.split(b"\n", 1)
            self._observe(line)
        if len(self._buffer) > self._max_line_bytes:
            # Drop only this oversized partial line and keep observing: a
            # later terminal event must still be recognized, and state stays
            # bounded. Bytes on the wire are always forwarded regardless.
            self._buffer = b""
            self._dropped_lines += 1

    def finish(self) -> None:
        if self._buffer:
            self._observe(self._buffer)
            self._buffer = b""

    def _observe(self, line: bytes) -> None:
        stripped = line.strip()
        if not stripped.startswith(b"data:"):
            return
        data = stripped[5:].strip()
        if not data:
            return
        if data == b"[DONE]":
            self._terminal = True
            return
        try:
            parsed = json.loads(data)
        except (json.JSONDecodeError, UnicodeDecodeError):
            return
        if not isinstance(parsed, Mapping):
            return
        if self._protocol == "responses":
            resp_obj = parsed.get("response")
            rid = resp_obj.get("id") if isinstance(resp_obj, Mapping) else parsed.get("id")
            if isinstance(rid, str) and rid:
                self._response_id = rid
            usage = parsed.get("usage")
            if isinstance(usage, Mapping):
                self._usage = usage
            if parsed.get("type") in (
                "response.completed",
                "response.incomplete",
                "response.failed",
            ):
                # A truncated or failed response is still a terminal event:
                # treat it as such and keep whatever usage it reported.
                self._terminal = True
                resp = parsed.get("response")
                if isinstance(resp, Mapping) and isinstance(resp.get("usage"), Mapping):
                    self._usage = resp["usage"]
            return
        if self._protocol == "anthropic_messages":
            event_type = parsed.get("type")
            if event_type == "message_start":
                msg = parsed.get("message")
                if isinstance(msg, Mapping) and isinstance(msg.get("usage"), Mapping):
                    self._anthropic_usage = dict(msg["usage"])
                    self._usage = dict(self._anthropic_usage)
            elif event_type == "message_delta":
                delta_usage = parsed.get("usage")
                if isinstance(delta_usage, Mapping):
                    self._anthropic_usage.update(delta_usage)
                    self._usage = dict(self._anthropic_usage)
            elif event_type == "message_stop":
                self._terminal = True
            return
        usage = parsed.get("usage")
        if isinstance(usage, Mapping):
            self._usage = usage
        choices = parsed.get("choices")
        if isinstance(choices, list):
            for choice in choices:
                if isinstance(choice, Mapping) and choice.get("finish_reason"):
                    self._terminal = True

    @property
    def usage(self) -> Mapping[str, object] | None:
        return self._usage

    @property
    def complete(self) -> bool:
        """A terminal SSE signal was observed; absence is never completion."""
        return self._terminal

    @property
    def response_id(self) -> str | None:
        return self._response_id


class _RelayStreamingResponse(StreamingResponse):
    """StreamingResponse that also cleans up if the stream is never iterated."""

    def __init__(
        self,
        content: AsyncIterator[bytes],
        *,
        status_code: int,
        headers: Mapping[str, str],
        cleanup: Callable[[str], Awaitable[None]],
    ) -> None:
        super().__init__(content, status_code=status_code, headers=headers)
        self._cleanup = cleanup

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        try:
            await super().__call__(scope, receive, send)
        except asyncio.CancelledError:
            await self._cleanup("client_cancelled")
            raise
        except (OSError, ClientDisconnect):
            await self._cleanup("client_disconnected")
            raise
        except BaseException:
            await self._cleanup("stream_aborted")
            raise
        else:
            await self._cleanup("complete")


@dataclass
class _Timing:
    """One interception lifecycle, measured with a monotonic clock."""

    started: float
    classification_ms: int | None = None
    optimization_ms: int | None = None
    upstream_latency_ms: int | None = None
    streaming_ms: int | None = None

    def total_ms(self) -> int:
        return _elapsed_ms(self.started)


def _elapsed_ms(started: float) -> int:
    return max(0, int((time.monotonic() - started) * 1000))


@dataclass(frozen=True)
class RecoveryBoundary:
    surface: str
    workspace_id: str
    verified: bool
    detail: str


def _recovery_payload_matches(payload: Mapping[str, object] | None, original: bytes) -> bool:
    if payload is None or payload.get("status") != "ok":
        return False
    encoded = payload.get("content_b64")
    if not isinstance(encoded, str):
        return False
    try:
        recovered = base64.b64decode(encoded, validate=True)
    except (ValueError, TypeError):
        return False
    return recovered == original


async def _cli_json(workspace: Path, *arguments: str) -> dict[str, object] | None:
    """Invoke the actual CLI interface as a separate process."""

    def invoke() -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [
                sys.executable,
                "-m",
                "terse",
                *arguments,
                "--workspace",
                str(workspace),
                "--json",
            ],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )

    completed = await asyncio.to_thread(invoke)
    try:
        payload = json.loads(completed.stdout)
    except json.JSONDecodeError:
        return None
    return payload if isinstance(payload, dict) else None


def _mcp_payload(result: object) -> dict[str, object] | None:
    structured = getattr(result, "structured_content", None)
    if isinstance(structured, Mapping):
        return dict(structured)
    content = getattr(result, "content", None)
    if isinstance(content, list) and content:
        text = getattr(content[0], "text", None)
        if isinstance(text, str):
            try:
                parsed = json.loads(text)
            except json.JSONDecodeError:
                return None
            return parsed if isinstance(parsed, dict) else None
    return None


async def _mcp_recover(workspace: Path, ref: str) -> dict[str, object] | None:
    """Invoke the actual MCP stdio interface as a separate process."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    parameters = StdioServerParameters(
        command=sys.executable,
        args=["-m", "terse", "mcp", "--workspace", str(workspace)],
        cwd=str(workspace),
    )
    with open(os.devnull, "w", encoding="utf-8") as errlog:
        async with (
            stdio_client(parameters, errlog=errlog) as (read_stream, write_stream),
            ClientSession(read_stream, write_stream) as session,
        ):
            await session.initialize()
            result = await session.call_tool("recover", {"ref": ref})
    return _mcp_payload(result)


async def verify_recovery_boundary(service: TerseService, *, surface: str) -> RecoveryBoundary:
    """Prove exact recovery through the declared surface's real interface.

    A synthetic probe (no user data) is retained in this workspace and then
    recovered through the actual CLI subprocess or MCP stdio server that the
    receiving harness would use, and compared byte-exactly. For the CLI the
    workspace identity reported by that interface is checked as well. The
    harness's own access to the surface remains an explicit operator
    declaration, not something the interceptor can observe.
    """
    probe = f"terse-recovery-probe:{uuid.uuid4().hex}".encode()
    try:
        digest = await asyncio.to_thread(
            service.store.put_blob,
            probe,
            ref_id="interceptor-probe",
            relpath="<interceptor-probe>",
            expires_at=time.time() + 600.0,
        )
    except Exception as exc:  # noqa: BLE001 - unknown capability preserves original
        return RecoveryBoundary(
            surface=surface,
            workspace_id=service.scope.workspace_id,
            verified=False,
            detail=f"probe_retention_failed:{type(exc).__name__}",
        )
    ref = f"blob:{digest}"
    verified = False
    detail = "unsupported_surface"
    try:
        if surface == "cli":
            payload = await _cli_json(service.root, "recover", "--ref", ref)
            status = await _cli_json(service.root, "status")
            identity_ok = (
                status is not None and status.get("workspace_id") == service.scope.workspace_id
            )
            verified = identity_ok and _recovery_payload_matches(payload, probe)
            if verified:
                detail = "ok"
            elif not identity_ok:
                detail = "workspace_identity_mismatch"
            else:
                detail = str(payload.get("status") if payload else "invalid_cli_output")
        elif surface == "mcp":
            try:
                payload = await asyncio.wait_for(_mcp_recover(service.root, ref), timeout=60.0)
            except TimeoutError:
                payload = None
                detail = "probe_timeout"
            verified = _recovery_payload_matches(payload, probe)
            if verified:
                detail = "ok"
            elif detail != "probe_timeout":
                detail = str(payload.get("status") if payload else "invalid_mcp_output")
    except Exception as exc:  # noqa: BLE001 - unknown capability preserves original
        verified, detail = False, f"probe_failed:{type(exc).__name__}"
    return RecoveryBoundary(
        surface=surface,
        workspace_id=service.scope.workspace_id,
        verified=verified,
        detail=detail,
    )


class RequestInterceptor:
    """ASGI app plus upstream forwarding for one configured endpoint."""

    def __init__(
        self,
        config: InterceptorConfig,
        *,
        transport: httpx2.AsyncBaseTransport | None = None,
        service: TerseService | None = None,
    ) -> None:
        self.config = config
        self._transport = transport
        self._service = service
        self._optimize_lock = asyncio.Lock()
        self._recovery_probe_lock = asyncio.Lock()
        self._recovery_boundary: RecoveryBoundary | None = None
        self._sessions: dict[str, SessionCompactionState] = {}
        self._recorded_pass_slots: dict[str, set[str]] = {}
        self._shared_client: httpx2.AsyncClient | None = None
        self._shared_stream_client: httpx2.AsyncClient | None = None
        self._inflight_count = 0
        self.telemetry_drop_count = 0
        self.usage_record_drop_count = 0

    @contextlib.asynccontextmanager
    async def _lifespan(self, _app: Starlette) -> AsyncIterator[None]:
        if self._transport is None:
            self._shared_client = self._client(streaming=False)
            self._shared_stream_client = self._client(streaming=True)
        try:
            yield
        finally:
            shared = self._shared_client
            shared_stream = self._shared_stream_client
            self._shared_client = None
            self._shared_stream_client = None
            if shared is not None:
                await _close_quietly(shared)
            if shared_stream is not None:
                await _close_quietly(shared_stream)

    def app(self) -> Starlette:
        paths = PROTOCOL_PATHS[self.config.resolved_protocol]
        routes = [Route(path, self.chat_completions, methods=["POST"]) for path in sorted(paths)]
        return Starlette(routes=routes, lifespan=self._lifespan)

    def _acquire_client(self, *, streaming: bool) -> tuple[httpx2.AsyncClient, bool]:
        shared = self._shared_stream_client if streaming else self._shared_client
        if shared is not None:
            return shared, False
        return self._client(streaming=streaming), True

    def _client(self, *, streaming: bool) -> httpx2.AsyncClient:
        timeout = (
            httpx2.Timeout(
                connect=self.config.timeout_seconds,
                read=self.config.stream_idle_timeout_seconds,
                write=self.config.timeout_seconds,
                pool=self.config.timeout_seconds,
            )
            if streaming
            else httpx2.Timeout(self.config.timeout_seconds)
        )
        return httpx2.AsyncClient(
            transport=self._transport,
            timeout=timeout,
            follow_redirects=False,
            trust_env=False,
        )

    async def chat_completions(self, request: Request) -> Response:
        if self._inflight_count >= self.config.max_concurrent_requests:
            return _error_response(
                503,
                "interceptor concurrency limit reached",
                error_type="overloaded_error",
                code="overloaded",
            )
        self._inflight_count += 1
        request_id = _safe_request_id(request.headers.get("x-request-id"))
        req_token = CURRENT_REQUEST_ID.set(request_id)
        try:
            timing = _Timing(started=time.monotonic())
            body = await _read_bounded(request, self.config.max_request_bytes)
            if body is None:
                return _error_response(
                    413,
                    "request exceeds the configured interception bound",
                    error_type="invalid_request_error",
                    code="request_too_large",
                )
            parsed = _parse_json_object(body)
            stream = bool(parsed.get("stream")) if parsed is not None else False
            optimized = 0
            bypassed = 0
            epoch_triggered = False
            deferred_savings_tokens = 0
            schema_bytes_saved = 0
            grounding_injected = False
            tools_pruned = 0
            system_bytes_saved = 0
            cache_breakpoints_added = 0
            stateful_delta_used = False
            session_key = ""
            sent_input_count = 0
            sent_input_digest = ""
            forward_body = body
            if self.config.optimize and parsed is not None:
                try:
                    outcome = await self._optimize(parsed, body, timing)
                except Exception as exc:  # noqa: BLE001 - optimization must fail open
                    # Fail-Open Safety: an unexpected optimization failure (for
                    # example a payload with an unencodable lone surrogate) must
                    # never drop a request that could be forwarded untouched.
                    LOG.warning(
                        "request optimization failed; forwarding original (%s)",
                        type(exc).__name__,
                    )
                else:
                    forward_body = outcome.body
                    optimized = outcome.optimized
                    bypassed = outcome.bypassed
                    epoch_triggered = outcome.epoch_triggered
                    deferred_savings_tokens = outcome.deferred_savings_tokens
                    schema_bytes_saved = outcome.schema_bytes_saved
                    grounding_injected = outcome.grounding_injected
                    tools_pruned = outcome.tools_pruned
                    system_bytes_saved = outcome.system_bytes_saved
                    cache_breakpoints_added = outcome.cache_breakpoints_added
                    stateful_delta_used = outcome.stateful_delta_used
                    session_key = outcome.session_key
                    sent_input_count = outcome.sent_input_count
                    sent_input_digest = outcome.sent_input_digest
            original_request_bytes = exact_bytes(body)
            try:
                if stream:
                    return await self._forward_streaming(
                        request,
                        forward_body,
                        request_id=request_id,
                        original_request_bytes=original_request_bytes,
                        timing=timing,
                        optimized=optimized,
                        bypassed=bypassed,
                        epoch_triggered=epoch_triggered,
                        deferred_savings_tokens=deferred_savings_tokens,
                        schema_bytes_saved=schema_bytes_saved,
                        grounding_injected=grounding_injected,
                        tools_pruned=tools_pruned,
                        system_bytes_saved=system_bytes_saved,
                        cache_breakpoints_added=cache_breakpoints_added,
                        stateful_delta_used=stateful_delta_used,
                        session_key=session_key,
                        sent_input_count=sent_input_count,
                        sent_input_digest=sent_input_digest,
                    )
                return await self._forward_once(
                    request,
                    forward_body,
                    request_id=request_id,
                    original_request_bytes=original_request_bytes,
                    timing=timing,
                    optimized=optimized,
                    bypassed=bypassed,
                    epoch_triggered=epoch_triggered,
                    deferred_savings_tokens=deferred_savings_tokens,
                    schema_bytes_saved=schema_bytes_saved,
                    grounding_injected=grounding_injected,
                    tools_pruned=tools_pruned,
                    system_bytes_saved=system_bytes_saved,
                    cache_breakpoints_added=cache_breakpoints_added,
                    stateful_delta_used=stateful_delta_used,
                    session_key=session_key,
                    sent_input_count=sent_input_count,
                    sent_input_digest=sent_input_digest,
                )
            except ClientDisconnected:
                self._record(
                    self._measurement(
                        request_id=request_id,
                        stream=stream,
                        request_body=forward_body,
                        original_request_bytes=original_request_bytes,
                        timing=timing,
                        optimized=optimized,
                        bypassed=bypassed,
                        epoch_triggered=epoch_triggered,
                        deferred_savings_tokens=deferred_savings_tokens,
                        schema_bytes_saved=schema_bytes_saved,
                        grounding_injected=grounding_injected,
                        tools_pruned=tools_pruned,
                        system_bytes_saved=system_bytes_saved,
                        cache_breakpoints_added=cache_breakpoints_added,
                        stateful_delta_used=stateful_delta_used,
                        error="client_disconnected",
                        stream_outcome="client_disconnected" if stream else None,
                    )
                )
                return Response(status_code=499)
        finally:
            CURRENT_REQUEST_ID.reset(req_token)
            self._inflight_count = max(0, self._inflight_count - 1)

    async def _forward_once(
        self,
        request: Request,
        body: bytes,
        *,
        request_id: str,
        original_request_bytes: int,
        timing: _Timing,
        optimized: int,
        bypassed: int,
        epoch_triggered: bool = False,
        deferred_savings_tokens: int = 0,
        schema_bytes_saved: int = 0,
        grounding_injected: bool = False,
        tools_pruned: int = 0,
        system_bytes_saved: int = 0,
        cache_breakpoints_added: int = 0,
        stateful_delta_used: bool = False,
        session_key: str = "",
        sent_input_count: int = 0,
        sent_input_digest: str = "",
    ) -> Response:
        headers = _upstream_request_headers(request)

        def measure(**fields: Any) -> InterceptionMeasurement:
            return self._measurement(
                request_id=request_id,
                request_body=body,
                original_request_bytes=original_request_bytes,
                timing=timing,
                optimized=optimized,
                bypassed=bypassed,
                epoch_triggered=epoch_triggered,
                deferred_savings_tokens=deferred_savings_tokens,
                schema_bytes_saved=schema_bytes_saved,
                grounding_injected=grounding_injected,
                tools_pruned=tools_pruned,
                system_bytes_saved=system_bytes_saved,
                cache_breakpoints_added=cache_breakpoints_added,
                stateful_delta_used=stateful_delta_used,
                **fields,
            )

        client, owns_client = self._acquire_client(streaming=False)
        async with contextlib.AsyncExitStack() as stack:
            if owns_client:
                stack.push_async_callback(_close_quietly, client)
            upstream_request = client.build_request(
                "POST", self.config.upstream_url, content=body, headers=headers
            )
            upstream: httpx2.Response | None = None
            upstream_started = time.monotonic()
            try:
                upstream = await self._send_with_disconnect(client, upstream_request, request)
                content = await _read_response_bounded(upstream, self.config.max_response_bytes)
            except ResponseTooLarge:
                self._record(measure(stream=False, error="response_too_large"))
                return _error_response(
                    502,
                    "authorized upstream response exceeds the observation bound",
                    error_type="upstream_error",
                    code="upstream_response_too_large",
                )
            except httpx2.HTTPError as exc:
                self._record(measure(stream=False, error=type(exc).__name__))
                return _error_response(
                    502,
                    "authorized upstream request failed",
                    error_type="upstream_error",
                    code=type(exc).__name__,
                )
            finally:
                timing.upstream_latency_ms = _elapsed_ms(upstream_started)
                if upstream is not None:
                    await _close_quietly(upstream)
            assert upstream is not None
            raw_usage = usage_from_protocol_body(self.config.resolved_protocol, content)
            provider_usage = self._provider_usage(raw_usage, request_id, upstream)
            if self.config.stateful_responses and self.config.resolved_protocol == "responses":
                self._update_session_response_state(
                    session_key,
                    status_code=upstream.status_code,
                    response_id=_response_id_from_body(self.config.resolved_protocol, content),
                    sent_input_count=sent_input_count,
                    sent_input_digest=sent_input_digest,
                    stateful_delta_used=stateful_delta_used,
                )
            self._record(
                measure(
                    stream=False,
                    response_body=content,
                    status_code=upstream.status_code,
                    provider_usage=provider_usage,
                )
            )
            response = Response(content=content, status_code=upstream.status_code)
            response.raw_headers = _downstream_raw_headers(
                upstream.headers, content_length=len(content)
            )
            return response

    async def _forward_streaming(
        self,
        request: Request,
        body: bytes,
        *,
        request_id: str,
        original_request_bytes: int,
        timing: _Timing,
        optimized: int,
        bypassed: int,
        epoch_triggered: bool = False,
        deferred_savings_tokens: int = 0,
        schema_bytes_saved: int = 0,
        grounding_injected: bool = False,
        tools_pruned: int = 0,
        system_bytes_saved: int = 0,
        cache_breakpoints_added: int = 0,
        stateful_delta_used: bool = False,
        session_key: str = "",
        sent_input_count: int = 0,
        sent_input_digest: str = "",
    ) -> Response:
        headers = _upstream_request_headers(request)

        def measure(**fields: Any) -> InterceptionMeasurement:
            return self._measurement(
                request_id=request_id,
                request_body=body,
                original_request_bytes=original_request_bytes,
                timing=timing,
                optimized=optimized,
                bypassed=bypassed,
                epoch_triggered=epoch_triggered,
                deferred_savings_tokens=deferred_savings_tokens,
                schema_bytes_saved=schema_bytes_saved,
                grounding_injected=grounding_injected,
                tools_pruned=tools_pruned,
                system_bytes_saved=system_bytes_saved,
                cache_breakpoints_added=cache_breakpoints_added,
                stateful_delta_used=stateful_delta_used,
                **fields,
            )

        async with contextlib.AsyncExitStack() as stack:
            client, owns_client = self._acquire_client(streaming=True)
            if owns_client:
                stack.push_async_callback(_close_quietly, client)
            upstream_request = client.build_request(
                "POST", self.config.upstream_url, content=body, headers=headers
            )
            upstream_started = time.monotonic()
            try:
                upstream = await self._send_with_disconnect(client, upstream_request, request)
            except httpx2.HTTPError as exc:
                self._record(
                    measure(stream=True, error=type(exc).__name__, stream_outcome="upstream_error")
                )
                return _error_response(
                    502,
                    "authorized upstream request failed",
                    error_type="upstream_error",
                    code=type(exc).__name__,
                )
            stack.push_async_callback(_close_quietly, upstream)
            timing.upstream_latency_ms = _elapsed_ms(upstream_started)
            if upstream.status_code >= 400:
                # Error envelopes are ordinary JSON even for streaming requests:
                # relay status, headers and body exactly instead of a fake stream.
                # The same observation bound applies to this buffered path.
                try:
                    content = await _read_response_bounded(upstream, self.config.max_response_bytes)
                except ResponseTooLarge:
                    self._record(
                        measure(
                            stream=True,
                            error="response_too_large",
                            stream_outcome="upstream_error",
                        )
                    )
                    return _error_response(
                        502,
                        "authorized upstream response exceeds the observation bound",
                        error_type="upstream_error",
                        code="upstream_response_too_large",
                    )
                except httpx2.HTTPError as exc:
                    self._record(
                        measure(
                            stream=True, error=type(exc).__name__, stream_outcome="upstream_error"
                        )
                    )
                    return _error_response(
                        502,
                        "authorized upstream request failed",
                        error_type="upstream_error",
                        code=type(exc).__name__,
                    )
                raw_usage = usage_from_protocol_body(self.config.resolved_protocol, content)
                provider_usage = self._provider_usage(raw_usage, request_id, upstream)
                if self.config.stateful_responses and self.config.resolved_protocol == "responses":
                    self._update_session_response_state(
                        session_key,
                        status_code=upstream.status_code,
                        response_id=None,
                        sent_input_count=sent_input_count,
                        sent_input_digest=sent_input_digest,
                        stateful_delta_used=stateful_delta_used,
                    )
                self._record(
                    measure(
                        stream=True,
                        response_body=content,
                        status_code=upstream.status_code,
                        provider_usage=provider_usage,
                        stream_outcome="error_response",
                    )
                )
                response = Response(content=content, status_code=upstream.status_code)
                response.raw_headers = _downstream_raw_headers(
                    upstream.headers, content_length=len(content)
                )
                return response

            observer = SseUsageObserver(protocol=self.config.resolved_protocol)
            state = {"response_bytes": 0, "finalized": False}

            async def finalize(outcome: str, error: str | None = None) -> None:
                if state["finalized"]:
                    return
                state["finalized"] = True
                observer.finish()
                if outcome == "complete" and not observer.complete:
                    # A response that was never iterated (or ended early) cannot
                    # be reported as a successful completion.
                    outcome = "incomplete"
                await _close_quietly(upstream)
                if owns_client:
                    await _close_quietly(client)
                provider_usage = self._provider_usage(observer.usage, request_id, upstream)
                if self.config.stateful_responses and self.config.resolved_protocol == "responses":
                    self._update_session_response_state(
                        session_key,
                        status_code=upstream.status_code,
                        response_id=observer.response_id if outcome == "complete" else None,
                        sent_input_count=sent_input_count,
                        sent_input_digest=sent_input_digest,
                        stateful_delta_used=stateful_delta_used,
                    )
                self._record(
                    measure(
                        stream=True,
                        response_bytes=state["response_bytes"],
                        status_code=upstream.status_code,
                        provider_usage=provider_usage,
                        stream_outcome=outcome,
                        error=error or ("incomplete_stream" if outcome == "incomplete" else None),
                    )
                )

            async def relay() -> AsyncIterator[bytes]:
                stream_started = time.monotonic()
                cancelled = False
                disconnected = False
                error: str | None = None
                try:
                    async for chunk in upstream.aiter_bytes():
                        observer.feed(chunk)
                        state["response_bytes"] += len(chunk)
                        yield chunk
                except asyncio.CancelledError:
                    cancelled = True
                    raise
                except GeneratorExit:
                    disconnected = True
                    raise
                except httpx2.HTTPError as exc:
                    error = type(exc).__name__
                    raise
                finally:
                    timing.streaming_ms = _elapsed_ms(stream_started)
                    if cancelled:
                        outcome = "client_cancelled"
                    elif disconnected:
                        outcome = "client_disconnected"
                    elif error is not None:
                        outcome = "upstream_error"
                    elif observer.complete:
                        outcome = "complete"
                    else:
                        outcome = "incomplete"
                    await finalize(outcome, error)
                if not observer.complete:
                    # A clean upstream EOF without a terminal signal is still an
                    # interruption: abort downstream instead of completing it.
                    raise IncompleteStream

            response = _RelayStreamingResponse(
                relay(),
                status_code=upstream.status_code,
                headers={},
                cleanup=finalize,
            )
            response.raw_headers = _downstream_raw_headers(upstream.headers, content_length=None)
            # Transfer cleanup ownership to _RelayStreamingResponse.
            stack.pop_all()
            return response

    async def _send_with_disconnect(
        self,
        client: httpx2.AsyncClient,
        upstream_request: httpx2.Request,
        request: Request,
    ) -> httpx2.Response:
        send = asyncio.create_task(client.send(upstream_request, stream=True))
        disconnect = asyncio.create_task(_wait_for_disconnect(request))
        try:
            done, _ = await asyncio.wait({send, disconnect}, return_when=asyncio.FIRST_COMPLETED)
            if send in done:
                return send.result()
            send.cancel()
            with contextlib.suppress(asyncio.CancelledError, httpx2.HTTPError):
                await send
            raise ClientDisconnected
        finally:
            if not send.done():
                send.cancel()
                with contextlib.suppress(asyncio.CancelledError, httpx2.HTTPError):
                    await send
            if not disconnect.done():
                disconnect.cancel()
                with contextlib.suppress(asyncio.CancelledError):
                    await disconnect
            elif not disconnect.cancelled():
                disconnect.exception()

    def _service_instance(self) -> TerseService:
        if self._service is None:
            assert self.config.workspace is not None
            self._service = TerseService(
                self.config.workspace,
                snapshot_blobs=True,
                record_decisions=self.config.record_decisions,
            )
        return self._service

    async def _recovery_ready(self) -> bool:
        """Prove exact recovery once before any tool message is transformed.

        Unknown recovery capability preserves the original: it never
        transforms on the strength of snapshot retention alone.
        """
        if self._recovery_boundary is not None:
            return self._recovery_boundary.verified
        surface = self.config.recovery_surface or "unknown"
        # A dedicated lock: the probe can run subprocesses/MCP sessions for
        # tens of seconds and must not block filtering or grounding of other
        # requests on the shared optimize lock.
        async with self._recovery_probe_lock:
            if self._recovery_boundary is None:
                try:
                    boundary = await verify_recovery_boundary(
                        self._service_instance(),
                        surface=surface,
                    )
                except Exception as exc:  # noqa: BLE001 - unknown capability preserves original
                    LOG.warning("recovery boundary unavailable: %s", type(exc).__name__)
                    boundary = RecoveryBoundary(
                        surface=surface, workspace_id="", verified=False, detail="probe_failed"
                    )
                self._recovery_boundary = boundary
                if not boundary.verified:
                    LOG.warning(
                        "optimization disabled: recovery boundary not verified (%s)",
                        boundary.detail,
                    )
        return self._recovery_boundary.verified

    async def _recovery_matches(self, ref: object, original: str) -> bool:
        """Revalidate exact recovery before exposing the reduced view."""
        if not isinstance(ref, str) or not ref:
            return False
        try:
            result = await asyncio.to_thread(self._service_instance().recover, ref)
        except Exception:  # noqa: BLE001 - uncertain recovery preserves original
            return False
        return result.status == "ok" and result.data == original.encode("utf-8")

    async def _build_grounding_pack_with_meta(
        self, user_text: str
    ) -> tuple[str | None, tuple[tuple[str, str], ...]]:
        async with self._optimize_lock:
            try:
                return await asyncio.to_thread(
                    self._service_instance().build_grounding_pack_with_meta,
                    user_text,
                    budget_tokens=self.config.grounding_budget_tokens,
                    adaptive=self.config.adaptive_rendering,
                )
            except Exception:  # noqa: BLE001 - grounding is strictly additive
                return None, ()

    async def _optimize(
        self, payload: dict[str, Any], original: bytes, timing: _Timing
    ) -> _OptimizeOutcome:
        protocol = self.config.resolved_protocol
        active = self.config.active_context
        classification_started = time.monotonic()
        conversation = decode_request(protocol, payload)
        session_state = self._sessions.get(conversation.session_key)
        live_slot_ids = {res.slot_id for res in conversation.tool_results}
        pruned_state = _prune_session_state(session_state, live_slot_ids)
        if pruned_state is not session_state:
            if pruned_state is None:
                self._sessions.pop(conversation.session_key, None)
            else:
                self._sessions[conversation.session_key] = pruned_state
        session_state = pruned_state
        policy = CompilationPolicy(
            epoch_watermark_tokens=self.config.epoch_watermark_tokens,
            search_emission_min_bytes=1536 if active else 4096,
            age_out_min_bytes=1024 if active else 2048,
            enable_dedup=active,
            enable_structural_read_fold=active,
            structural_read_min_bytes=1024 if active else 2048,
            enable_structured_shell_status=active,
            enable_grounding_dedup=active,
            enable_volatile_dedup=active,
            enable_command_supersession=active,
        )
        plan = plan_compilation(conversation, policy=policy, state=session_state)
        timing.classification_ms = _elapsed_ms(classification_started)

        if not conversation.tool_results and not active:
            timing.optimization_ms = 0
            return _OptimizeOutcome(original)

        compacted_tools: list[dict[str, Any]] | None = None
        schema_bytes_saved = 0
        tools_pruned = 0
        system_trim: object | None = None
        system_bytes_saved = 0
        kept_tool_names: tuple[str, ...] | None = (
            session_state.kept_tool_names if session_state is not None else None
        )
        user_grounding: tuple[str, str] | None = None
        grounding_state = session_state.grounded_user if session_state is not None else None
        grounded_files = session_state.grounded_files if session_state is not None else ()
        called_tool_names = frozenset(c.name for c in conversation.tool_calls if c.name)
        pruned_tool_names: frozenset[str] = frozenset()

        if active:
            raw_tools = payload.get("tools")
            working_payload: Mapping[str, object] = payload
            pruned_tools: list[dict[str, Any]] | None = None
            if self.config.prune_tools and isinstance(raw_tools, list) and raw_tools:
                pinned_set = frozenset(kept_tool_names) if kept_tool_names is not None else None
                pruned_tools, tools_pruned, kept_set = prune_unused_tools(
                    protocol,
                    payload,
                    user_text=(
                        conversation.first_user_text or " ".join(conversation.recent_intent_texts)
                    ),
                    called_tools=called_tool_names,
                    pinned_keep=pinned_set,
                )
                if kept_set:
                    kept_tool_names = tuple(sorted(kept_set))
                if pruned_tools is not None:
                    working_payload = {**payload, "tools": pruned_tools}
                    raw_tool_names: set[str] = set()
                    for rt in raw_tools:
                        if isinstance(rt, Mapping):
                            fn_map = rt.get("function")
                            nm = (
                                fn_map.get("name")
                                if protocol == "chat_completions" and isinstance(fn_map, Mapping)
                                else rt.get("name")
                            )
                            if isinstance(nm, str) and nm:
                                raw_tool_names.add(nm)
                    pruned_tool_names = frozenset(raw_tool_names - kept_set)
            compacted_inner, _inner_saved = compact_tool_schemas(
                protocol, working_payload, aggressive=True, ultra=True
            )
            final_tools = compacted_inner if compacted_inner is not None else pruned_tools
            if final_tools is not None and isinstance(raw_tools, list):
                orig_tools_bytes = len(
                    json.dumps(raw_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
                )
                new_tools_bytes = len(
                    json.dumps(final_tools, ensure_ascii=False, separators=(",", ":")).encode(
                        "utf-8"
                    )
                )
                saved = orig_tools_bytes - new_tools_bytes
                if saved > 0:
                    compacted_tools = final_tools
                    schema_bytes_saved = saved
            if self.config.trim_system_prompt and pruned_tool_names:
                system_trim, system_bytes_saved = trim_system_for_pruned_tools(
                    protocol, payload, pruned_tool_names=pruned_tool_names
                )
            if (
                conversation.first_user_slot_id
                and conversation.first_user_text
                and "<terse-workspace-context" not in conversation.first_user_text
            ):
                slot_id = conversation.first_user_slot_id
                raw_text = conversation.first_user_text
                src_digest = hashlib.sha256(raw_text.encode("utf-8")).hexdigest()
                if (
                    grounding_state is not None
                    and grounding_state[0] == slot_id
                    and digest_matches(grounding_state[1], src_digest)
                ):
                    user_grounding = (slot_id, grounding_state[2])
                else:
                    pack, new_grounded_files = await self._build_grounding_pack_with_meta(raw_text)
                    if pack:
                        sep = "\n" if raw_text.endswith("\n") else "\n\n"
                        enriched = f"{raw_text}{sep}{pack}"
                        user_grounding = (slot_id, enriched)
                        grounding_state = (slot_id, src_digest, enriched)
                        grounded_files = new_grounded_files

        cache_pending = active and self.config.protocol_caching and protocol == "anthropic_messages"
        stateful_eligible = (
            active
            and self.config.stateful_responses
            and protocol == "responses"
            and session_state is not None
            and bool(session_state.last_response_id)
            and not session_state.stateful_disabled
        )
        raw_input_items = payload.get("input") if protocol == "responses" else None
        raw_input_count = len(raw_input_items) if isinstance(raw_input_items, list) else 0
        raw_input_digest = (
            canonical_input_prefix_digest(raw_input_items)
            if isinstance(raw_input_items, list)
            else ""
        )

        if (
            not plan.actions
            and compacted_tools is None
            and user_grounding is None
            and system_trim is None
            and not cache_pending
            and not stateful_eligible
        ):
            if self.config.record_decisions and conversation.tool_results:
                await self._record_bypassed_slots(
                    conversation.session_key,
                    conversation.tool_results,
                    policy=policy,
                )
            if self.config.stateful_responses and protocol == "responses":
                self._remember_session(
                    conversation.session_key,
                    SessionCompactionState(
                        committed_frontier=(
                            session_state.committed_frontier if session_state is not None else -1
                        ),
                        committed_slots=(
                            session_state.committed_slots if session_state is not None else ()
                        ),
                        grounded_user=grounding_state,
                        grounded_files=grounded_files,
                        kept_tool_names=kept_tool_names,
                        last_response_id=(
                            session_state.last_response_id if session_state is not None else None
                        ),
                        last_sent_input_count=(
                            session_state.last_sent_input_count if session_state is not None else 0
                        ),
                        last_sent_input_digest=(
                            session_state.last_sent_input_digest
                            if session_state is not None
                            else ""
                        ),
                        stateful_disabled=(
                            session_state.stateful_disabled if session_state is not None else False
                        ),
                    ),
                )
            timing.optimization_ms = 0
            return _OptimizeOutcome(
                body=original,
                optimized=0,
                bypassed=len(conversation.tool_results),
                epoch_triggered=plan.epoch_triggered,
                deferred_savings_tokens=plan.deferred_savings_tokens,
                session_key=conversation.session_key,
                sent_input_count=raw_input_count,
                sent_input_digest=raw_input_digest,
            )

        recovery_ok = False
        if plan.actions:
            recovery_ok = await self._recovery_ready()
            if (
                not recovery_ok
                and compacted_tools is None
                and user_grounding is None
                and system_trim is None
                and not cache_pending
                and not stateful_eligible
            ):
                timing.optimization_ms = 0
                return _OptimizeOutcome(
                    body=original,
                    optimized=0,
                    bypassed=len(conversation.tool_results),
                    epoch_triggered=False,
                    deferred_savings_tokens=plan.deferred_savings_tokens,
                    session_key=conversation.session_key,
                    sent_input_count=raw_input_count,
                    sent_input_digest=raw_input_digest,
                )

        results_by_slot = {res.slot_id: res for res in conversation.tool_results}
        patches: dict[str, str] = {}
        filtered_slots: set[str] = set()
        committed_updates: dict[str, tuple[str, str]] = (
            session_state.slot_map() if session_state is not None else {}
        )
        transformed_count = 0
        optimization_started = time.monotonic()
        try:
            if recovery_ok:
                for action in plan.actions:
                    res = results_by_slot.get(action.slot_id)
                    if res is None:
                        continue
                    content = res.content
                    if already_transformed(content):
                        continue
                    src_digest = hashlib.sha256(content.encode("utf-8")).hexdigest()

                    if action.mode == "reuse":
                        if (
                            digest_matches(action.cached_source_digest, src_digest)
                            and action.cached_output
                            and already_transformed(action.cached_output)
                        ):
                            patches[action.slot_id] = action.cached_output
                            transformed_count += 1
                        continue

                    if action.mode in ("emission_shell", "emission_search"):
                        tool_name = res.origin.name if res.origin is not None else None
                        command = res.origin.command if res.origin is not None else ""
                        if action.mode == "emission_search":
                            filtered_slots.add(action.slot_id)
                            reply = await self._filter(
                                {
                                    "tool": tool_name or "grep",
                                    "command": command or "rg",
                                    "output": content,
                                    "status": "success",
                                    "exit_code": 0,
                                    "snapshot_original": True,
                                    "query_terms": list(action.query_terms),
                                    "neutral": active,
                                    "adaptive": self.config.adaptive_rendering,
                                }
                            )
                        else:
                            from terse.core.interception import observable_execution_status

                            status = observable_execution_status(
                                content,
                                command=command,
                                allow_structured_footer=active,
                            )
                            if status is None:
                                continue
                            filtered_slots.add(action.slot_id)
                            reply = await self._filter(
                                {
                                    "tool": tool_name or "tool",
                                    "command": command,
                                    "output": content,
                                    "status": status.status,
                                    "exit_code": status.exit_code,
                                    "snapshot_original": True,
                                    "query_terms": list(action.query_terms),
                                    "neutral": active,
                                    "adaptive": self.config.adaptive_rendering,
                                }
                            )
                        reduced = reply.get("output")
                        if reply.get("action") != "transform" or not isinstance(reduced, str):
                            continue
                        if not await self._recovery_matches(reply.get("recover_ref"), content):
                            continue
                        patches[action.slot_id] = reduced
                        committed_updates[action.slot_id] = (src_digest, reduced)
                        transformed_count += 1
                        continue

                    if action.mode == "emission_read_fold":
                        probe = structural_fold_read_result(
                            content,
                            path=action.file_path or "<file>",
                            digest="0" * 64,
                            query_terms=action.query_terms,
                            neutral=active,
                        )
                        if probe is None:
                            continue
                        digest = await self._retain_snapshot(
                            content,
                            mechanism="tool_output_reduction",
                            format_name="read_fold",
                            diagnostics=(action.reason,),
                        )
                        if digest is None:
                            continue
                        folded = structural_fold_read_result(
                            content,
                            path=action.file_path or "<file>",
                            digest=digest,
                            query_terms=action.query_terms,
                            neutral=active,
                        )
                        if folded is None:
                            continue
                        compacted = folded
                    elif action.mode == "grounding_dup":
                        digest = await self._retain_snapshot(
                            content,
                            mechanism="tool_output_reduction",
                            format_name="grounding_dup",
                            diagnostics=(action.reason,),
                        )
                        if digest is None:
                            continue
                        compacted = (
                            f"[file {action.file_path or '<file>'}: "
                            "identical to Turn-0 workspace context above]\n"
                            + neutral_recovery_line(digest).strip()
                        )
                    elif action.mode == "duplicate":
                        digest = await self._retain_snapshot(
                            content,
                            mechanism="history_compaction",
                            format_name="duplicate_stub",
                            diagnostics=(action.reason,),
                        )
                        if digest is None:
                            continue
                        compacted = (
                            "[duplicate output unchanged from earlier turn]\n"
                            + neutral_recovery_line(digest).strip()
                        )
                    else:
                        # emission_read | supersession | age_out -> snapshot + structural fold/stub
                        folded_probe = (
                            structural_fold_read_result(
                                content,
                                path=action.file_path or "<file>",
                                digest="0" * 64,
                                query_terms=action.query_terms,
                                neutral=active,
                            )
                            if active and action.mode == "emission_read"
                            else None
                        )
                        is_non_read_supersession = action.mode == "supersession" and (
                            res.origin is None or res.origin.tool_class != "read"
                        )
                        fmt = (
                            "read_fold"
                            if folded_probe is not None
                            else (
                                "aged_stub"
                                if action.mode == "age_out"
                                else (
                                    "superseded_stub" if is_non_read_supersession else "read_stub"
                                )
                            )
                        )
                        mechanism = (
                            "history_compaction"
                            if action.mode in ("supersession", "age_out")
                            else "tool_output_reduction"
                        )
                        digest = await self._retain_snapshot(
                            content,
                            mechanism=mechanism,
                            format_name=fmt,
                            diagnostics=(action.reason,),
                        )
                        if digest is None:
                            continue
                        if folded_probe is not None:
                            folded_real = structural_fold_read_result(
                                content,
                                path=action.file_path or "<file>",
                                digest=digest,
                                query_terms=action.query_terms,
                                neutral=active,
                            )
                            if folded_real is None:
                                continue
                            compacted = folded_real
                        elif action.mode == "age_out" or is_non_read_supersession:
                            tool_name = res.origin.name if res.origin is not None else "tool"
                            compacted = compact_aged_tool_result(
                                content,
                                tool_name=tool_name,
                                reason=action.reason,
                                digest=digest,
                                query_terms=action.query_terms,
                                neutral=active,
                            )
                        else:
                            compacted = compact_read_result(
                                content,
                                path=action.file_path or "<file>",
                                reason=action.reason,
                                digest=digest,
                                query_terms=action.query_terms,
                                neutral=active,
                            )
                    orig_tokens = estimate_tokens(len(content.encode("utf-8")))
                    new_tokens = estimate_tokens(len(compacted.encode("utf-8")))
                    if new_tokens >= orig_tokens:
                        continue
                    if not await self._recovery_matches(f"blob:{digest}", content):
                        continue
                    patches[action.slot_id] = compacted
                    committed_updates[action.slot_id] = (src_digest, compacted)
                    transformed_count += 1
        finally:
            if self.config.record_decisions and conversation.tool_results:
                await self._record_bypassed_slots(
                    conversation.session_key,
                    conversation.tool_results,
                    policy=policy,
                    patched_slots=frozenset(patches),
                    filtered_slots=frozenset(filtered_slots),
                )
            timing.optimization_ms = _elapsed_ms(optimization_started)

        bypassed = max(0, len(conversation.tool_results) - transformed_count)
        if (
            not patches
            and compacted_tools is None
            and user_grounding is None
            and system_trim is None
            and not cache_pending
            and not stateful_eligible
        ):
            return _OptimizeOutcome(
                body=original,
                optimized=0,
                bypassed=bypassed,
                epoch_triggered=plan.epoch_triggered if recovery_ok else False,
                deferred_savings_tokens=plan.deferred_savings_tokens,
                session_key=conversation.session_key,
                sent_input_count=raw_input_count,
                sent_input_digest=raw_input_digest,
            )
        cache_breakpoints_added = 0
        stateful_delta_used = False
        full_input_count = raw_input_count
        full_input_digest = raw_input_digest
        if active:
            patched_payload = apply_active_patches(
                protocol,
                payload,
                tool_patches=patches,
                user_grounding=user_grounding,
                compacted_tools=compacted_tools,
                system_trim=system_trim,
            )
            if self.config.protocol_caching and protocol == "anthropic_messages":
                cached_payload, cache_breakpoints_added = apply_anthropic_cache_control(
                    patched_payload
                )
                if cached_payload is not None:
                    patched_payload = cached_payload
            full_items = patched_payload.get("input") if protocol == "responses" else None
            if isinstance(full_items, list):
                full_input_count = len(full_items)
                full_input_digest = canonical_input_prefix_digest(full_items)
            expected_prev_resp_id: str | None = None
            expected_prefix_count = 0
            if (
                stateful_eligible
                and not (plan.epoch_triggered and recovery_ok)
                and session_state is not None
                and session_state.last_response_id
                and session_state.last_sent_input_count > 0
            ):
                delta_payload = apply_responses_stateful_delta(
                    patched_payload,
                    previous_response_id=session_state.last_response_id,
                    sent_input_count=session_state.last_sent_input_count,
                    sent_input_digest=session_state.last_sent_input_digest,
                )
                if delta_payload is not None:
                    patched_payload = delta_payload
                    stateful_delta_used = True
                    expected_prev_resp_id = session_state.last_response_id
                    expected_prefix_count = session_state.last_sent_input_count
            integrity = verify_active_request(
                protocol,
                payload,
                patched_payload,
                patched_tool_slots=frozenset(patches),
                grounded_user_slot=user_grounding[0] if user_grounding is not None else None,
                tools_compacted=compacted_tools is not None,
                allow_tool_pruning=self.config.prune_tools and tools_pruned > 0,
                protected_tool_names=called_tool_names,
                allow_system_trim=self.config.trim_system_prompt and system_trim is not None,
                allow_cache_control=cache_breakpoints_added > 0,
                allow_stateful_delta=stateful_delta_used,
                expected_previous_response_id=expected_prev_resp_id,
                expected_prefix_count=expected_prefix_count,
            )
        else:
            patched_payload = apply_patches(protocol, payload, patches)
            integrity = verify_protocol_request(
                protocol, payload, patched_payload, frozenset(patches)
            )
        if not integrity.ok:
            LOG.warning("intercepted request optimization discarded: %s", integrity.reason)
            return _OptimizeOutcome(
                body=original,
                optimized=0,
                bypassed=len(conversation.tool_results),
                epoch_triggered=False,
                deferred_savings_tokens=plan.deferred_savings_tokens,
                session_key=conversation.session_key,
                sent_input_count=raw_input_count,
                sent_input_digest=raw_input_digest,
            )
        self._remember_session(
            conversation.session_key,
            SessionCompactionState(
                committed_frontier=plan.next_frontier
                if recovery_ok
                else (session_state.committed_frontier if session_state is not None else -1),
                committed_slots=tuple(
                    (k, v[0], v[1]) for k, v in sorted(committed_updates.items())
                ),
                grounded_user=grounding_state,
                grounded_files=grounded_files,
                kept_tool_names=kept_tool_names,
                last_response_id=(
                    session_state.last_response_id if session_state is not None else None
                ),
                last_sent_input_count=(
                    session_state.last_sent_input_count if session_state is not None else 0
                ),
                last_sent_input_digest=(
                    session_state.last_sent_input_digest if session_state is not None else ""
                ),
                stateful_disabled=(
                    session_state.stateful_disabled if session_state is not None else False
                ),
            ),
        )
        optimized = json.dumps(patched_payload, ensure_ascii=False, separators=(",", ":")).encode(
            "utf-8"
        )
        return _OptimizeOutcome(
            body=optimized,
            optimized=transformed_count,
            bypassed=bypassed,
            epoch_triggered=plan.epoch_triggered if recovery_ok else False,
            deferred_savings_tokens=plan.deferred_savings_tokens,
            schema_bytes_saved=schema_bytes_saved if compacted_tools is not None else 0,
            grounding_injected=user_grounding is not None,
            tools_pruned=tools_pruned,
            system_bytes_saved=system_bytes_saved if system_trim is not None else 0,
            cache_breakpoints_added=cache_breakpoints_added,
            stateful_delta_used=stateful_delta_used,
            session_key=conversation.session_key,
            sent_input_count=full_input_count,
            sent_input_digest=full_input_digest,
        )

    def _update_session_response_state(
        self,
        session_key: str,
        *,
        status_code: int | None,
        response_id: str | None,
        sent_input_count: int,
        sent_input_digest: str,
        stateful_delta_used: bool,
    ) -> None:
        if not session_key:
            return
        cur = self._sessions.get(session_key)
        if cur is None:
            return
        if status_code is not None and status_code >= 400 and stateful_delta_used:
            self._remember_session(
                session_key,
                SessionCompactionState(
                    committed_frontier=cur.committed_frontier,
                    committed_slots=cur.committed_slots,
                    grounded_user=cur.grounded_user,
                    grounded_files=cur.grounded_files,
                    kept_tool_names=cur.kept_tool_names,
                    last_response_id=None,
                    last_sent_input_count=0,
                    last_sent_input_digest="",
                    stateful_disabled=True,
                ),
            )
            return
        if (
            status_code is not None
            and 200 <= status_code < 300
            and response_id
            and sent_input_count > 0
            and not cur.stateful_disabled
        ):
            self._remember_session(
                session_key,
                SessionCompactionState(
                    committed_frontier=cur.committed_frontier,
                    committed_slots=cur.committed_slots,
                    grounded_user=cur.grounded_user,
                    grounded_files=cur.grounded_files,
                    kept_tool_names=cur.kept_tool_names,
                    last_response_id=response_id,
                    last_sent_input_count=sent_input_count,
                    last_sent_input_digest=sent_input_digest,
                    stateful_disabled=False,
                ),
            )

    def _remember_session(self, session_key: str, state: SessionCompactionState) -> None:
        if session_key in self._sessions:
            # Refresh recency: dict order is the LRU order.
            del self._sessions[session_key]
        elif len(self._sessions) >= MAX_TRACKED_SESSIONS:
            oldest = next(iter(self._sessions))
            del self._sessions[oldest]
            self._recorded_pass_slots.pop(oldest, None)
        self._sessions[session_key] = state

    def _record_bypass_decision(self, *, reason: str) -> None:
        service = self._service_instance()
        if not self.config.record_decisions:
            return
        try:
            service.store.record_usage(
                {
                    "kind": "optimization",
                    "run_id": service.eval_run_id,
                    "mechanism": "tool_output_reduction",
                    "action": "pass",
                    "format": "unknown",
                    "diagnostics": [reason],
                    "recover_ref": None,
                }
            )
        except (OSError, sqlite3.Error, ValueError, TypeError) as exc:
            self.usage_record_drop_count += 1
            LOG.warning("bypass usage record dropped (%s)", type(exc).__name__)

    async def _record_bypassed_slots(
        self,
        session_key: str,
        tool_results: Sequence[Any],
        *,
        policy: CompilationPolicy,
        patched_slots: frozenset[str] = frozenset(),
        filtered_slots: frozenset[str] = frozenset(),
    ) -> None:
        if not self.config.record_decisions:
            return
        if (
            session_key not in self._recorded_pass_slots
            and len(self._recorded_pass_slots) >= MAX_TRACKED_SESSIONS
        ):
            oldest_key = next(iter(self._recorded_pass_slots))
            del self._recorded_pass_slots[oldest_key]
        seen = self._recorded_pass_slots.setdefault(session_key, set())
        pending_reasons: list[str] = []
        for res in tool_results:
            slot_id = res.slot_id
            if slot_id in patched_slots or slot_id in filtered_slots or slot_id in seen:
                continue
            if len(seen) >= MAX_PASS_SLOTS_PER_SESSION:
                break
            content = res.content
            if already_transformed(content):
                seen.add(slot_id)
                continue
            seen.add(slot_id)
            size_bytes = len(content.encode("utf-8"))
            is_read = res.origin is not None and res.origin.tool_class == "read"
            small_threshold = (
                policy.structural_read_min_bytes
                if (is_read and policy.enable_structural_read_fold)
                else BYPASS_MAX_BYTES
            )
            if looks_sensitive(content):
                reason = "sensitive"
            elif size_bytes <= small_threshold:
                reason = "small output bypass"
            else:
                reason = "unsupported"
            pending_reasons.append(reason)
        if pending_reasons:
            async with self._optimize_lock:
                for reason in pending_reasons:
                    await asyncio.to_thread(self._record_bypass_decision, reason=reason)

    async def _retain_snapshot(
        self,
        content: str,
        *,
        mechanism: str,
        format_name: str,
        diagnostics: tuple[str, ...],
    ) -> str | None:
        async with self._optimize_lock:
            try:
                return await asyncio.to_thread(
                    self._service_instance().retain_tool_snapshot,
                    content,
                    mechanism=mechanism,
                    format_name=format_name,
                    diagnostics=diagnostics,
                )
            except Exception as exc:  # noqa: BLE001 - uncertain retention preserves original
                LOG.warning("snapshot retention unavailable: %s", type(exc).__name__)
                return None

    async def _filter(self, payload: dict[str, object]) -> dict[str, Any]:
        async with self._optimize_lock:
            try:
                reply = await asyncio.to_thread(
                    self._service_instance().filter_tool_output, payload
                )
            except Exception as exc:  # noqa: BLE001 - uncertain optimization preserves original
                LOG.warning("tool-output optimization unavailable: %s", type(exc).__name__)
                return {"action": "pass", "output": str(payload.get("output") or "")}
        return reply

    # Measurement helpers
    def _provider_usage(
        self,
        usage: Mapping[str, object] | None,
        request_id: str,
        upstream: httpx2.Response,
    ) -> ProviderUsage | None:
        provider = urlsplit(self.config.upstream_url).netloc or "upstream"
        provider_request_id = _safe_id(upstream.headers.get("x-request-id")) or request_id
        # Transport alone does not establish identical token semantics across
        # providers: keep them UNKNOWN unless version-specific evidence for
        # this upstream says otherwise.
        protocol = self.config.resolved_protocol
        if protocol == "responses":
            return responses_provider_usage(
                usage,
                provider=provider,
                request_id=provider_request_id,
                attempt_id="1",
                semantics="unknown",
            )
        if protocol == "anthropic_messages":
            return anthropic_provider_usage(
                usage,
                provider=provider,
                request_id=provider_request_id,
                attempt_id="1",
                semantics="unknown",
            )
        return openai_provider_usage(
            usage,
            provider=provider,
            request_id=provider_request_id,
            attempt_id="1",
            semantics="unknown",
        )

    def _measurement(
        self,
        *,
        request_id: str,
        stream: bool,
        request_body: bytes,
        timing: _Timing,
        optimized: int,
        bypassed: int,
        epoch_triggered: bool = False,
        deferred_savings_tokens: int = 0,
        schema_bytes_saved: int = 0,
        grounding_injected: bool = False,
        tools_pruned: int = 0,
        system_bytes_saved: int = 0,
        cache_breakpoints_added: int = 0,
        stateful_delta_used: bool = False,
        original_request_bytes: int | None = None,
        response_body: bytes | None = None,
        response_bytes: int | None = None,
        status_code: int | None = None,
        provider_usage: ProviderUsage | None = None,
        stream_outcome: str | None = None,
        error: str | None = None,
    ) -> InterceptionMeasurement:
        measured_bytes = exact_bytes(response_body) if response_body is not None else response_bytes
        return InterceptionMeasurement(
            recorded_at=datetime.now(UTC).isoformat(timespec="milliseconds").replace("+00:00", "Z"),
            request_id=request_id,
            attempt_id="1",
            stream=stream,
            request_bytes=exact_bytes(request_body),
            request_token_estimate=estimate_tokens(exact_bytes(request_body)),
            original_request_bytes=original_request_bytes,
            original_request_token_estimate=(
                estimate_tokens(original_request_bytes)
                if original_request_bytes is not None
                else None
            ),
            response_bytes=measured_bytes,
            response_token_estimate=(
                estimate_tokens(measured_bytes) if measured_bytes is not None else None
            ),
            status_code=status_code,
            provider_usage=provider_usage,
            optimized_messages=optimized,
            bypassed_messages=bypassed,
            classification_ms=timing.classification_ms,
            optimization_ms=timing.optimization_ms,
            upstream_latency_ms=timing.upstream_latency_ms,
            streaming_ms=timing.streaming_ms,
            total_ms=timing.total_ms(),
            stream_outcome=stream_outcome,
            error=error,
            protocol=self.config.resolved_protocol,
            epoch_triggered=epoch_triggered,
            deferred_savings_tokens=deferred_savings_tokens,
            schema_bytes_saved=schema_bytes_saved,
            grounding_injected=grounding_injected,
            tools_pruned=tools_pruned,
            system_bytes_saved=system_bytes_saved,
            cache_breakpoints_added=cache_breakpoints_added,
            stateful_delta_used=stateful_delta_used,
        )

    def _record(self, measurement: InterceptionMeasurement) -> None:
        LOG.info(
            "intercept request_id=%s attempt=%s stream=%s status=%s request_bytes=%d "
            "response_bytes=%s provider_usage=%s optimized=%d bypassed=%d "
            "total_ms=%s outcome=%s error=%s",
            measurement.request_id,
            measurement.attempt_id,
            measurement.stream,
            measurement.status_code,
            measurement.request_bytes,
            measurement.response_bytes,
            "reported" if measurement.provider_usage else "unavailable",
            measurement.optimized_messages,
            measurement.bypassed_messages,
            measurement.total_ms,
            measurement.stream_outcome,
            measurement.error,
        )
        if self.config.record_path is None:
            return
        try:
            self.config.record_path.parent.mkdir(parents=True, exist_ok=True)
            with self.config.record_path.open("a", encoding="utf-8") as handle:
                handle.write(json.dumps(measurement.to_dict(), sort_keys=True) + "\n")
        except OSError as exc:
            self.telemetry_drop_count += 1
            LOG.warning("measurement record not written: %s", type(exc).__name__)


async def _wait_for_disconnect(request: Request) -> None:
    while True:
        message = await request.receive()
        if message["type"] == "http.disconnect":
            return


async def _close_quietly(resource: object) -> None:
    close = getattr(resource, "aclose", None)
    if close is None:
        return
    try:
        await close()
    except Exception as exc:  # noqa: BLE001 - best-effort cleanup on failed streams
        LOG.warning("resource close failed (%s)", type(exc).__name__)


async def _read_bounded(request: Request, limit: int) -> bytes | None:
    chunks: list[bytes] = []
    size = 0
    async for chunk in request.stream():
        size += len(chunk)
        if size > limit:
            return None
        chunks.append(chunk)
    return b"".join(chunks)


_SAFE_ID = re.compile(r"^[A-Za-z0-9._:-]{1,128}$")


def _safe_id(value: str | None) -> str | None:
    """Accept only bounded correlation identifiers; arbitrary text is dropped."""
    if not value or not _SAFE_ID.fullmatch(value):
        return None
    return value


def _safe_request_id(value: str | None) -> str:
    return _safe_id(value) or f"terse-{uuid.uuid4().hex}"


async def _read_response_bounded(response: httpx2.Response, limit: int) -> bytes:
    chunks: list[bytes] = []
    size = 0
    async for chunk in response.aiter_bytes():
        size += len(chunk)
        if size > limit:
            raise ResponseTooLarge
        chunks.append(chunk)
    return b"".join(chunks)


def _parse_json_object(body: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(body)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return None
    return parsed if isinstance(parsed, dict) else None


def run_interceptor(config: InterceptorConfig) -> None:
    """Serve the interceptor in the foreground until interrupted."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    parts = urlsplit(config.upstream_url)
    safe_upstream = f"{parts.scheme}://{parts.netloc}{parts.path}"
    if not config.optimize:
        mode = "observe"
    elif config.trim_system_prompt:
        mode = "max"
    elif config.active_context:
        mode = "balanced"
    else:
        mode = "passive"
    sys.stderr.write(
        f"terse intercept listening=http://{config.host}:{config.port}/v1 "
        f"upstream={safe_upstream} protocol={config.resolved_protocol} "
        f"mode={mode} recovery={config.recovery_surface or 'none'} "
        f"workspace={config.workspace}\n"
        f"  tip: point OpenCode provider baseURL to http://{config.host}:{config.port}/v1\n"
    )
    sys.stderr.flush()
    app = RequestInterceptor(config).app()
    uvicorn.run(
        app,
        host=config.host,
        port=config.port,
        log_level="warning",
        access_log=False,
    )
