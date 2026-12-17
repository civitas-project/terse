"""Pure policy for the optional request-interception surface.

No HTTP, no I/O, no credentials. The policy classifies an OpenAI-compatible
Chat Completions payload, identifies protected information and eligible tool
results, extracts only observable execution identity, and verifies that an
optimized request changed nothing except the content of authorized tool
messages.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from terse.core.optimization import (
    MARKER,
    extract_query_terms,
    is_already_transformed,
    looks_sensitive,
    strip_read_wrapper,
)
from terse.core.protocols import CanonicalConversation, CanonicalToolResult

PROTECTED_ROLES = frozenset({"system", "developer", "user", "assistant"})
TOOL_ROLE = "tool"
_TOOL_MESSAGE_FIELDS = frozenset({"role", "tool_call_id", "name", "content"})

_EXIT_CODE_PATTERNS = (
    re.compile(r"<exit[_-]?code>\s*(-?\d+)\s*</exit[_-]?code>", re.IGNORECASE),
    re.compile(r"\bexit[\s_-]*code\b\s*[:=]\s*(-?\d+)", re.IGNORECASE),
    re.compile(r"\[exit\s+code\s+(-?\d+)\]", re.IGNORECASE),
)


@dataclass(frozen=True)
class ChatRequestClassification:
    message_count: int
    eligible: tuple[int, ...]
    protected: tuple[int, ...]
    unsupported: tuple[str, ...]


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return value if isinstance(value, Mapping) else None


def classify_chat_request(payload: Mapping[str, object]) -> ChatRequestClassification:
    """Classify messages: only text tool results are eligible for reduction.

    System/developer instructions, user constraints, assistant history and
    tool schemas are protected. Tool messages with non-text content or no
    correlation identity are protected and reported as unsupported.
    """
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return ChatRequestClassification(0, (), (), ("messages:missing_or_not_a_list",))
    eligible: list[int] = []
    protected: list[int] = []
    unsupported: list[str] = []
    for index, raw in enumerate(raw_messages):
        message = _as_mapping(raw)
        if message is None:
            protected.append(index)
            unsupported.append(f"message[{index}]:not_an_object")
            continue
        if message.get("role") != TOOL_ROLE:
            protected.append(index)
            continue
        content = message.get("content")
        tool_call_id = message.get("tool_call_id")
        if not isinstance(content, str) or not content:
            protected.append(index)
            unsupported.append(f"message[{index}]:tool_content_not_text")
            continue
        if not isinstance(tool_call_id, str) or not tool_call_id:
            protected.append(index)
            unsupported.append(f"message[{index}]:tool_call_id_missing")
            continue
        eligible.append(index)
    return ChatRequestClassification(
        message_count=len(raw_messages),
        eligible=tuple(eligible),
        protected=tuple(protected),
        unsupported=tuple(unsupported),
    )


@dataclass(frozen=True)
class ToolOrigin:
    """Observable identity of the assistant tool call a result belongs to."""

    tool_call_id: str
    function_name: str
    command: str


def tool_origin_index(messages: Sequence[object]) -> dict[str, ToolOrigin]:
    """Map tool_call_id to its assistant-declared function identity.

    Only assistant messages are read, and only to classify the matching tool
    result; they are never modified.
    """
    origins: dict[str, ToolOrigin] = {}
    for raw in messages:
        message = _as_mapping(raw)
        if message is None or message.get("role") != "assistant":
            continue
        calls = message.get("tool_calls")
        if not isinstance(calls, list):
            continue
        for raw_call in calls:
            call = _as_mapping(raw_call)
            if call is None:
                continue
            call_id = call.get("id")
            function = _as_mapping(call.get("function"))
            if not isinstance(call_id, str) or not call_id or function is None:
                continue
            name = function.get("name")
            command = _command_from_arguments(function.get("arguments"))
            origins[call_id] = ToolOrigin(
                tool_call_id=call_id,
                function_name=name if isinstance(name, str) and name else "tool",
                command=command,
            )
    return origins


def _command_from_arguments(arguments: object) -> str:
    if not isinstance(arguments, str):
        return ""
    try:
        parsed = json.loads(arguments)
    except (json.JSONDecodeError, UnicodeDecodeError):
        return ""
    if not isinstance(parsed, Mapping):
        return ""
    for key in ("command", "cmd", "script"):
        value = parsed.get(key)
        if isinstance(value, str) and value:
            return value
    return ""


@dataclass(frozen=True)
class ExecutionStatus:
    status: str  # success | failure
    exit_code: int


_STRUCTURED_PYTEST_RE = re.compile(
    r"(?m)^(?:={3,}\s*)?(\d+\s+(?:failed|passed|errors?|skipped|xfailed|xpassed|deselected)"
    r"(?:,\s*\d+\s+(?:failed|passed|errors?|skipped|xfailed|xpassed|deselected))*)\s+in\s+[\d.]+s(?:\s*={3,})?$"
)
_STRUCTURED_CARGO_RE = re.compile(r"(?m)^test result:\s+(ok|FAILED)\.")
_STRUCTURED_GO_RE = re.compile(r"(?m)^(ok|FAIL)\s+\S+\s+[\d.]+s")


def observable_execution_status(
    content: str,
    *,
    command: str = "",
    allow_structured_footer: bool = False,
) -> ExecutionStatus | None:
    """Status only when the tool result itself carries explicit evidence.

    Absent evidence returns ``None``: the caller preserves the original
    instead of guessing that the tool succeeded. When ``allow_structured_footer``
    is True and ``command`` identifies a known test runner (pytest/cargo/go),
    validated summary footers also establish execution status.
    """
    parsed: object = None
    try:
        parsed = json.loads(content)
    except (json.JSONDecodeError, UnicodeDecodeError):
        parsed = None
    envelope = _as_mapping(parsed)
    if envelope is not None:
        for key in ("exit_code", "exitCode"):
            value = envelope.get(key)
            if isinstance(value, int) and not isinstance(value, bool):
                return ExecutionStatus("success" if value == 0 else "failure", value)
    for pattern in _EXIT_CODE_PATTERNS:
        match = pattern.search(content)
        if match:
            code = int(match.group(1))
            return ExecutionStatus("success" if code == 0 else "failure", code)
    if allow_structured_footer and command:
        cmd_low = command.lower()
        if re.search(r"\b(?:pytest|py\.test)\b", cmd_low):
            matches = _STRUCTURED_PYTEST_RE.findall(content)
            if matches:
                last_summary = matches[-1].lower()
                failed = "failed" in last_summary or "error" in last_summary
                return ExecutionStatus("failure" if failed else "success", 1 if failed else 0)
        elif re.search(r"\bcargo\s+test\b", cmd_low):
            cargo_matches = _STRUCTURED_CARGO_RE.findall(content)
            if cargo_matches:
                failed = any(m == "FAILED" for m in cargo_matches)
                return ExecutionStatus("failure" if failed else "success", 1 if failed else 0)
        elif re.search(r"\bgo\s+test\b", cmd_low):
            go_matches = _STRUCTURED_GO_RE.findall(content)
            if go_matches:
                failed = any(m == "FAIL" for m in go_matches)
                return ExecutionStatus("failure" if failed else "success", 1 if failed else 0)
    return None


def already_transformed(content: str) -> bool:
    """Idempotence guard shared with the tool-interception surface."""
    return is_already_transformed(content)


@dataclass(frozen=True)
class IntegrityResult:
    ok: bool
    reason: str = ""


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr)


def verify_optimized_request(
    before: Mapping[str, object],
    after: Mapping[str, object],
    transformed: frozenset[int],
) -> IntegrityResult:
    """Independent check that only authorized tool-message content changed."""
    if set(before) != set(after):
        return IntegrityResult(False, "top_level_keys_changed")
    for key in before:
        if key == "messages":
            continue
        if _canonical(before[key]) != _canonical(after[key]):
            return IntegrityResult(False, f"top_level_field_changed:{key}")
    before_messages = before.get("messages")
    after_messages = after.get("messages")
    if not isinstance(before_messages, list) or not isinstance(after_messages, list):
        return IntegrityResult(False, "messages_not_a_list")
    if len(before_messages) != len(after_messages):
        return IntegrityResult(False, "message_count_changed")
    for index, (raw_before, raw_after) in enumerate(
        zip(before_messages, after_messages, strict=True)
    ):
        if index not in transformed:
            if _canonical(raw_before) != _canonical(raw_after):
                return IntegrityResult(False, f"unauthorized_message_changed:{index}")
            continue
        message_before = _as_mapping(raw_before)
        message_after = _as_mapping(raw_after)
        if message_before is None or message_after is None:
            return IntegrityResult(False, f"message_shape_invalid:{index}")
        if message_before.get("role") != TOOL_ROLE or message_after.get("role") != TOOL_ROLE:
            return IntegrityResult(False, f"non_tool_message_transformed:{index}")
        if set(message_before) != set(message_after):
            return IntegrityResult(False, f"tool_message_fields_changed:{index}")
        for field_name in _TOOL_MESSAGE_FIELDS - {"content"}:
            if message_before.get(field_name) != message_after.get(field_name):
                return IntegrityResult(False, f"tool_identity_changed:{index}:{field_name}")
        content_before = message_before.get("content")
        content_after = message_after.get("content")
        if not isinstance(content_after, str) or not content_after.startswith(MARKER):
            return IntegrityResult(False, f"unmarked_transform:{index}")
        if content_before == content_after:
            return IntegrityResult(False, f"transform_without_reduction:{index}")
    return IntegrityResult(True)


@dataclass(frozen=True)
class CompilationPolicy:
    """Deterministic admission and KV-cache epoch compaction thresholds."""

    emission_min_bytes: int = 1024
    read_emission_min_bytes: int = 16384
    search_emission_min_bytes: int = 4096
    age_out_min_turns: int = 3
    age_out_min_bytes: int = 2048
    epoch_watermark_tokens: int = 6000
    enable_supersession: bool = True
    enable_age_out: bool = True
    enable_query_aware: bool = True
    enable_dedup: bool = True
    enable_structural_read_fold: bool = False
    structural_read_min_bytes: int = 2048
    enable_structured_shell_status: bool = False
    enable_grounding_dedup: bool = False
    enable_volatile_dedup: bool = False
    enable_command_supersession: bool = False


@dataclass(frozen=True)
class SessionCompactionState:
    """Committed per-session compaction frontier and exact cached slot outputs."""

    committed_frontier: int = -1
    # Maps slot_id -> (source_digest_prefix, compacted_text)
    committed_slots: tuple[tuple[str, str, str], ...] = ()
    # (slot_id, orig_digest16, grounded_user_text)
    grounded_user: tuple[str, str, str] | None = None
    # Maps exact relpath -> full sha256 of whole verbatim file body in Turn-0
    # grounding (legacy 16-hex prefixes remain accepted on read)
    grounded_files: tuple[tuple[str, str], ...] = ()
    # Pinned set of tool names kept across turns for KV-cache stability
    kept_tool_names: tuple[str, ...] | None = None
    # Opt-in stateful /v1/responses delta continuation state
    last_response_id: str | None = None
    last_sent_input_count: int = 0
    last_sent_input_digest: str = ""
    stateful_disabled: bool = False

    def slot_map(self) -> dict[str, tuple[str, str]]:
        return {slot_id: (digest, text) for slot_id, digest, text in self.committed_slots}


@dataclass(frozen=True)
class SlotAction:
    slot_id: str
    mode: str  # emission_* | supersession | age_out | reuse | duplicate | grounding_dup
    reason: str
    file_path: str
    query_terms: tuple[str, ...]
    estimated_savings_tokens: int
    cached_output: str = ""
    cached_source_digest: str = ""
    # Duplicate actions only: slot id of the original this stub is anchored to.
    duplicate_of: str = ""


@dataclass(frozen=True)
class CompilationPlan:
    actions: tuple[SlotAction, ...]
    epoch_triggered: bool
    deferred_savings_tokens: int
    query_terms: tuple[str, ...]
    next_frontier: int


def _normalize_path(path: str) -> str:
    """Conservative path identity: the raw string, unchanged.

    Leading dots, parent components, absolute roots, whitespace, case and
    Unicode are all significant. A leading ``./`` is not equated with its
    absence because the pure core cannot prove the same base directory and
    tool semantics; resolving against disk is forbidden here.
    """
    return path


def _exact_same(left: str, right: str) -> bool:
    """Byte-for-byte equality, sharing the original text when possible."""
    return left is right or left == right


def digest_matches(stored: str, actual: str) -> bool:
    """Compare a stored digest with a full SHA-256 hex digest.

    Legacy 16-hex prefixes remain accepted so previously persisted session
    state stays compatible; new values are always written in full.
    """
    if stored == actual:
        return True
    return len(stored) == 16 and actual.startswith(stored)


def _selector_map(selectors: tuple[tuple[str, str], ...]) -> dict[str, object]:
    return {key: json.loads(value) for key, value in selectors}


_LINE_UNIT_KEYS = frozenset({"start_line", "end_line", "line_start", "line_end", "line"})
_VERSION_KEYS = frozenset({"ref", "version", "rev", "commit", "sha"})


def _selector_unit(selectors: tuple[tuple[str, str], ...]) -> str:
    keys = {key for key, _ in selectors}
    return "line" if keys & _LINE_UNIT_KEYS else "generic"


def _read_slice(selectors: tuple[tuple[str, str], ...]) -> tuple[int, int] | None:
    """Best-effort [start, end] of a read selection; None when not comparable."""
    values = _selector_map(selectors)

    def number(key: str) -> int | None:
        value = values.get(key)
        return value if isinstance(value, int) and not isinstance(value, bool) else None

    for key in ("range", "lines"):
        value = values.get(key)
        if (
            isinstance(value, list)
            and len(value) == 2
            and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
        ):
            return (value[0], value[1])
    start = next(
        (
            number(k)
            for k in ("start_line", "line_start", "start", "offset")
            if number(k) is not None
        ),
        None,
    )
    end = next((number(k) for k in ("end_line", "line_end", "end") if number(k) is not None), None)
    limit = number("limit")
    if start is not None:
        if end is not None:
            return (start, end)
        if limit is not None:
            return (start, start + limit)
        line = number("line")
        if line is not None:
            return (line, line)
        return None
    line = number("line")
    if line is not None:
        return (line, line)
    return None


def _version_identity(selectors: tuple[tuple[str, str], ...]) -> tuple[tuple[str, str], ...]:
    return tuple(sorted((k, v) for k, v in selectors if k in _VERSION_KEYS))


def _slice_covers(later: tuple[tuple[str, str], ...], earlier: tuple[tuple[str, str], ...]) -> bool:
    """True when a later read provably covers the earlier slice."""
    if later == earlier:
        return True
    if _version_identity(later) != _version_identity(earlier):
        return False
    if not later:
        return True  # a full read supersedes any slice
    if not earlier:
        return False  # a partial read cannot supersede a full read
    later_range = _read_slice(later)
    earlier_range = _read_slice(earlier)
    if later_range is None or earlier_range is None:
        return False
    if _selector_unit(later) != _selector_unit(earlier):
        return False
    return later_range[0] <= earlier_range[0] and later_range[1] >= earlier_range[1]


def _estimate_stub_savings(raw_bytes: int) -> int:
    original_tokens = (raw_bytes + 3) // 4
    stub_tokens = 120
    return max(0, original_tokens - stub_tokens)


_VOLATILE_TIME_RE = re.compile(r"\bin\s+\d+(?:\.\d+)?s\b")
_VOLATILE_TS_RE = re.compile(
    r"\b\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?(?:Z|[+-]\d{2}:?\d{2})?\b"
)
_VOLATILE_ADDR_RE = re.compile(r"\b0x[0-9a-fA-F]{8,16}\b")
_VOLATILE_DURATION_RE = re.compile(r"\bduration\s*[:=]\s*\d+(?:\.\d+)?\s*m?s\b", re.IGNORECASE)


def _normalize_volatile_output(text: str) -> str:
    normalized = _VOLATILE_TIME_RE.sub("in <T>s", text)
    normalized = _VOLATILE_TS_RE.sub("<TS>", normalized)
    normalized = _VOLATILE_ADDR_RE.sub("<ADDR>", normalized)
    return _VOLATILE_DURATION_RE.sub("duration=<T>", normalized)


def _normalized_command(command: str) -> str:
    return " ".join(command.split())


def _is_superseded(
    res: CanonicalToolResult,
    reads_by_path: Mapping[str, Sequence[tuple[int, int, tuple[tuple[str, str], ...]]]],
    latest_edit_turn: Mapping[str, int],
    slot_pos: int,
) -> bool:
    origin = res.origin
    if origin is None or origin.tool_class != "read" or not origin.file_path:
        return False
    if not origin.identity_complete:
        return False
    norm = _normalize_path(origin.file_path)
    if latest_edit_turn.get(norm, -1) > res.turn_index:
        return True
    for later_pos, later_turn, later_selectors in reads_by_path.get(norm, ()):
        if later_pos <= slot_pos or later_turn < res.turn_index:
            continue
        if _slice_covers(later_selectors, origin.identity_selectors):
            return True
    return False


def _is_command_superseded(
    res: CanonicalToolResult,
    latest_cmd_turn: Mapping[tuple[str, str], int],
    latest_cmd_slot_pos: Mapping[tuple[str, str], int],
    slot_pos: int,
) -> bool:
    if res.origin is None or res.origin.tool_class not in ("shell", "search"):
        return False
    if not res.origin.identity_complete:
        return False
    norm_cmd = _normalized_command(res.origin.command)
    if not norm_cmd:
        return False
    cmd_key = (res.origin.name, norm_cmd)
    if latest_cmd_turn.get(cmd_key, -1) > res.turn_index:
        return True
    return latest_cmd_slot_pos.get(cmd_key, -1) > slot_pos


def plan_compilation(
    conversation: CanonicalConversation,
    *,
    policy: CompilationPolicy | None = None,
    state: SessionCompactionState | None = None,
) -> CompilationPlan:
    """Plan deterministic emission and KV-cache–aware epoch compaction.

    Already-committed slots are re-emitted via ``mode="reuse"`` so the prefix
    remains byte-identical across turns (preserving KV cache). Newly eligible
    retroactive slots (supersession + age-out) only trigger once their total
    estimated savings reach ``policy.epoch_watermark_tokens``.
    """
    pol = policy or CompilationPolicy()
    cur = state or SessionCompactionState()
    committed = cur.slot_map()
    query_terms = (
        extract_query_terms(conversation.recent_intent_texts) if pol.enable_query_aware else ()
    )

    latest_edit_turn: dict[str, int] = {}
    earliest_edit_turn: dict[str, int] = {}
    all_edit_turns_set: set[int] = set()
    for call in conversation.tool_calls:
        if call.tool_class == "edit":
            all_edit_turns_set.add(call.turn_index)
            if call.file_path:
                norm = _normalize_path(call.file_path)
                latest_edit_turn[norm] = max(latest_edit_turn.get(norm, -1), call.turn_index)
                if norm not in earliest_edit_turn or call.turn_index < earliest_edit_turn[norm]:
                    earliest_edit_turn[norm] = call.turn_index
    all_edit_turns = tuple(sorted(all_edit_turns_set))

    # Exact-duplicate pre-pass. Identity is the tool name, session scope, exact
    # path/command, semantic selectors and the full SHA-256 of the returned
    # text; a candidate also requires byte equality with its anchor. Committed
    # slots already hold stubs, so they never serve as duplicate anchors.
    # Disabled dedup never produces an anchor, so the whole hashing pass is
    # skipped rather than paying SHA-256 over every tool result for nothing.
    duplicate_anchor: dict[int, str] = {}
    if pol.enable_dedup:
        seen_exact_outputs: dict[tuple[object, ...], tuple[int, str, str]] = {}
        for pos, res in enumerate(conversation.tool_results):
            origin = res.origin
            if res.slot_id in committed:
                continue
            if already_transformed(res.content) or looks_sensitive(res.content):
                continue
            if origin is None or not origin.identity_complete:
                continue
            path = _normalize_path(origin.file_path)
            command = _normalized_command(origin.command)
            if not path and not command:
                continue
            content_for_hash = (
                _normalize_volatile_output(res.content)
                if pol.enable_volatile_dedup and origin.tool_class in ("shell", "search")
                else res.content
            )
            dedup_key = (
                origin.name,
                conversation.session_key,
                path,
                command,
                origin.identity_selectors,
                hashlib.sha256(content_for_hash.encode("utf-8")).hexdigest(),
            )
            prev = seen_exact_outputs.get(dedup_key)
            intervening_edit = prev is not None and any(
                prev[0] <= et <= res.turn_index for et in all_edit_turns
            )
            raw_bytes = len(res.content.encode("utf-8"))
            if (
                raw_bytes >= 512
                and prev is not None
                and not intervening_edit
                and _exact_same(prev[1], content_for_hash)
            ):
                duplicate_anchor[pos] = prev[2]
                continue
            seen_exact_outputs[dedup_key] = (res.turn_index, content_for_hash, res.slot_id)

    # Observable read history for slice-aware supersession. Duplicates and
    # already-committed slots are excluded: a stub must never be the reason an
    # earlier original is stubbed.
    reads_by_path: dict[str, list[tuple[int, int, tuple[tuple[str, str], ...]]]] = {}
    for pos, res in enumerate(conversation.tool_results):
        if pos in duplicate_anchor or res.slot_id in committed:
            continue
        origin = res.origin
        if origin is None or origin.tool_class != "read" or not origin.file_path:
            continue
        if not origin.identity_complete:
            continue
        reads_by_path.setdefault(_normalize_path(origin.file_path), []).append(
            (pos, res.turn_index, origin.identity_selectors)
        )

    latest_cmd_turn: dict[tuple[str, str], int] = {}
    latest_cmd_slot_pos: dict[tuple[str, str], int] = {}
    if pol.enable_command_supersession:
        for pos, res in enumerate(conversation.tool_results):
            if pos in duplicate_anchor or res.slot_id in committed:
                continue
            origin = res.origin
            if origin is None or origin.tool_class not in ("shell", "search"):
                continue
            if not origin.identity_complete:
                continue
            norm_cmd = _normalized_command(origin.command)
            if not norm_cmd:
                continue
            cmd_key = (origin.name, norm_cmd)
            latest_cmd_turn[cmd_key] = max(latest_cmd_turn.get(cmd_key, -1), res.turn_index)
            latest_cmd_slot_pos[cmd_key] = pos

    grounded_files_map = dict(cur.grounded_files)
    actions: list[SlotAction] = []
    retro_candidates: list[tuple[int, SlotAction]] = []
    committed_fallbacks: dict[str, SlotAction] = {}
    latest_turn = max(0, conversation.turns_count - 1)

    for pos, res in enumerate(conversation.tool_results):
        if already_transformed(res.content) or looks_sensitive(res.content):
            continue
        raw_bytes = len(res.content.encode("utf-8"))
        origin = res.origin
        tool_class = origin.tool_class if origin else "other"
        file_path = origin.file_path if origin else ""
        file_superseded = pol.enable_supersession and _is_superseded(
            res, reads_by_path, latest_edit_turn, pos
        )
        cmd_superseded = pol.enable_command_supersession and _is_command_superseded(
            res, latest_cmd_turn, latest_cmd_slot_pos, pos
        )

        if res.slot_id in committed:
            src_digest, cached_text = committed[res.slot_id]
            reuse_action = SlotAction(
                slot_id=res.slot_id,
                mode="reuse",
                reason="kv_cache_stable",
                file_path=file_path,
                query_terms=(),
                estimated_savings_tokens=0,
                cached_output=cached_text,
                cached_source_digest=src_digest,
            )
            cached_bytes = len(cached_text.encode("utf-8"))
            if cached_bytes > 1024 and (file_superseded or cmd_superseded):
                retro_candidates.append(
                    (
                        res.turn_index,
                        SlotAction(
                            slot_id=res.slot_id,
                            mode="supersession",
                            reason=(
                                "superseded_by_later_read_or_edit"
                                if file_superseded
                                else "superseded_by_later_command"
                            ),
                            file_path=file_path,
                            query_terms=(),
                            estimated_savings_tokens=max(0, (cached_bytes - 180) // 4),
                        ),
                    )
                )
                committed_fallbacks[res.slot_id] = reuse_action
            else:
                actions.append(reuse_action)
            continue

        anchor = duplicate_anchor.get(pos)
        if anchor is not None:
            actions.append(
                SlotAction(
                    slot_id=res.slot_id,
                    mode="duplicate",
                    reason="identical_to_earlier_turn",
                    file_path=file_path,
                    query_terms=(),
                    estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                    duplicate_of=anchor,
                )
            )
            continue

        # 1. Retroactive candidates: file-read/command supersession & temporal age-out.
        superseded = file_superseded or cmd_superseded
        turn_age = latest_turn - res.turn_index
        aged = (
            pol.enable_age_out
            and turn_age >= pol.age_out_min_turns
            and raw_bytes >= pol.age_out_min_bytes
        )
        if superseded and raw_bytes >= 512:
            retro_candidates.append(
                (
                    res.turn_index,
                    SlotAction(
                        slot_id=res.slot_id,
                        mode="supersession",
                        reason=(
                            "superseded_by_later_read_or_edit"
                            if file_superseded
                            else "superseded_by_later_command"
                        ),
                        file_path=file_path,
                        query_terms=(),
                        estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                    ),
                )
            )
            continue
        if aged:
            retro_candidates.append(
                (
                    res.turn_index,
                    SlotAction(
                        slot_id=res.slot_id,
                        mode="age_out",
                        reason=f"aged_{turn_age}_turns",
                        file_path=file_path,
                        query_terms=(),
                        estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                    ),
                )
            )
            continue

        # 2. At-emission candidates (deterministic, safe when query-conditioned).
        norm_path = _normalize_path(file_path)
        if (
            pol.enable_grounding_dedup
            and tool_class == "read"
            and raw_bytes >= 512
            and origin is not None
            and origin.identity_complete
            and not origin.identity_selectors
            and norm_path
            and norm_path in grounded_files_map
            and (
                norm_path not in earliest_edit_turn
                or res.turn_index < earliest_edit_turn[norm_path]
            )
        ):
            # grounded_files stores whole-file hashes: only a selector-free read
            # can legitimately equal one.
            unwrapped = strip_read_wrapper(res.content).strip()
            unwrapped_digest = hashlib.sha256(unwrapped.encode("utf-8")).hexdigest()
            if digest_matches(grounded_files_map[norm_path], unwrapped_digest):
                actions.append(
                    SlotAction(
                        slot_id=res.slot_id,
                        mode="grounding_dup",
                        reason="identical_to_turn0_grounding",
                        file_path=file_path,
                        query_terms=(),
                        estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                    )
                )
                continue
        if tool_class == "search" and raw_bytes >= pol.search_emission_min_bytes:
            actions.append(
                SlotAction(
                    slot_id=res.slot_id,
                    mode="emission_search",
                    reason="search_output",
                    file_path=file_path,
                    query_terms=query_terms,
                    estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                )
            )
        elif tool_class == "read" and raw_bytes >= pol.read_emission_min_bytes:
            actions.append(
                SlotAction(
                    slot_id=res.slot_id,
                    mode="emission_read",
                    reason="large_read_emission",
                    file_path=file_path,
                    query_terms=query_terms,
                    estimated_savings_tokens=_estimate_stub_savings(raw_bytes),
                )
            )
        elif (
            tool_class == "read"
            and pol.enable_structural_read_fold
            and raw_bytes >= pol.structural_read_min_bytes
        ):
            actions.append(
                SlotAction(
                    slot_id=res.slot_id,
                    mode="emission_read_fold",
                    reason="structural_fold",
                    file_path=file_path,
                    query_terms=query_terms,
                    estimated_savings_tokens=max(0, (raw_bytes // 4) // 2),
                )
            )
        elif raw_bytes > pol.emission_min_bytes and (
            res.origin is not None
            and observable_execution_status(
                res.content,
                command=res.origin.command,
                allow_structured_footer=pol.enable_structured_shell_status,
            )
            is not None
        ):
            actions.append(
                SlotAction(
                    slot_id=res.slot_id,
                    mode="emission_shell",
                    reason="shell_output",
                    file_path=file_path,
                    query_terms=query_terms,
                    estimated_savings_tokens=max(0, (raw_bytes // 4) // 2),
                )
            )

    # A duplicate must never be anchored to a slot that itself becomes a stub:
    # keep the original whenever the anchor is a retro compaction candidate.
    retro_slots = {act.slot_id for _turn, act in retro_candidates}
    if retro_slots:
        actions = [
            action
            for action in actions
            if not (action.mode == "duplicate" and action.duplicate_of in retro_slots)
        ]

    retro_savings = sum(act.estimated_savings_tokens for _t, act in retro_candidates)
    epoch_triggered = bool(retro_candidates) and retro_savings >= pol.epoch_watermark_tokens
    next_frontier = cur.committed_frontier
    deferred = 0
    if epoch_triggered:
        for turn_idx, act in retro_candidates:
            actions.append(act)
            if turn_idx > next_frontier:
                next_frontier = turn_idx
    else:
        deferred = retro_savings
        for _turn_idx, act in retro_candidates:
            fallback = committed_fallbacks.get(act.slot_id)
            if fallback is not None:
                actions.append(fallback)

    return CompilationPlan(
        actions=tuple(actions),
        epoch_triggered=epoch_triggered,
        deferred_savings_tokens=deferred,
        query_terms=query_terms,
        next_frontier=next_frontier,
    )
