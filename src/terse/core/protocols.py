"""Canonical conversation IR and lossless multi-protocol codecs (pure core).

Supports OpenAI Chat Completions (``/v1/chat/completions``), OpenAI Responses
API (``/v1/responses``), and Anthropic Messages API (``/v1/messages``).

Codecs perform lossless decode and patch-on-original so every non-patched field
(system/developer prompts, user constraints, assistant reasoning, tool schemas,
provider metadata, cache headers) remains canonically byte-identical, and an
independent integrity check verifies that invariant before forwarding.
"""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from terse.core.optimization import is_already_transformed

ProtocolKind = Literal["chat_completions", "responses", "anthropic_messages"]
ToolClass = Literal["shell", "read", "edit", "search", "other"]

_READ_TOOLS = frozenset({"read", "read_file", "view", "view_file", "cat", "open_file", "file_read"})
_EDIT_TOOLS = frozenset(
    {
        "edit",
        "edit_file",
        "write",
        "write_file",
        "replace",
        "patch",
        "apply_patch",
        "multiedit",
        "create_file",
    }
)
_SEARCH_TOOLS = frozenset(
    {"grep", "grep_search", "ripgrep", "rg", "search", "find_by_name", "glob", "list_dir", "ls"}
)
_SHELL_TOOLS = frozenset({"bash", "shell", "sh", "run_command", "exec", "terminal", "execute"})
_SEARCH_CMD = re.compile(r"^\s*(?:rg|grep|egrep|fgrep|ripgrep)\b")
_FILE_KEYS = (
    "file_path",
    "path",
    "filePath",
    "filename",
    "target_file",
    "TargetFile",
    "AbsolutePath",
)
_CMD_KEYS = ("command", "cmd", "script", "CommandLine")


@dataclass(frozen=True)
class IntegrityResult:
    ok: bool
    reason: str = ""


@dataclass(frozen=True)
class CanonicalToolCall:
    call_id: str
    name: str
    command: str
    file_path: str
    tool_class: ToolClass
    turn_index: int = 0
    # Semantic selectors (offset/limit/start/end/ref/version/...) exactly as
    # supplied, with presence preserved (zero is distinct from absent).
    identity_selectors: tuple[tuple[str, str], ...] = ()
    # False when the arguments were malformed, ambiguous or carried selector
    # semantics this decoder does not understand; such a call is never used as
    # a deduplication or supersession identity.
    identity_complete: bool = True


@dataclass(frozen=True)
class CanonicalToolResult:
    slot_id: str
    turn_index: int
    call_id: str
    content: str
    origin: CanonicalToolCall | None


@dataclass(frozen=True)
class CanonicalConversation:
    protocol: ProtocolKind
    turns_count: int
    recent_intent_texts: tuple[str, ...]
    tool_calls: tuple[CanonicalToolCall, ...]
    tool_results: tuple[CanonicalToolResult, ...]
    protected_count: int
    unsupported: tuple[str, ...]
    session_key: str
    first_user_slot_id: str = ""
    first_user_text: str = ""


def infer_protocol_from_url(upstream_url: str) -> ProtocolKind:
    """Infer wire protocol from an explicit upstream URL path."""
    without_query = upstream_url.split("?", 1)[0].split("#", 1)[0].rstrip("/")
    if without_query.endswith("/responses"):
        return "responses"
    if without_query.endswith("/messages"):
        return "anthropic_messages"
    return "chat_completions"


def _as_mapping(value: object) -> Mapping[str, object] | None:
    return value if isinstance(value, Mapping) else None


def _canonical(value: object) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, default=repr)


def _reject_duplicate_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise ValueError(f"duplicate key: {key}")
        seen.add(key)
    return dict(pairs)


def _parse_args(raw: object) -> tuple[Mapping[str, object] | None, bool]:
    """Parse tool arguments; ``ok`` is False for malformed or ambiguous JSON."""
    if raw is None:
        return None, True
    if isinstance(raw, Mapping):
        return raw, True
    if isinstance(raw, str):
        if not raw.strip():
            return None, True
        try:
            parsed = json.loads(raw, object_pairs_hook=_reject_duplicate_pairs)
        except (json.JSONDecodeError, UnicodeDecodeError, ValueError):
            return None, False
        return (parsed, True) if isinstance(parsed, Mapping) else (None, False)
    return None, False


def _extract_command(args: Mapping[str, object] | None) -> tuple[str, bool]:
    """First declared command alias, preserving zero/empty semantics exactly."""
    if args is None:
        return "", True
    values: list[str] = []
    for key in _CMD_KEYS:
        if key not in args:
            continue
        value = args[key]
        if not isinstance(value, str):
            return "", False
        if value:
            values.append(value)
    if len(set(values)) > 1:
        return "", False  # conflicting aliases: ambiguous identity
    return (values[0] if values else ""), True


def _extract_file_path(args: Mapping[str, object] | None) -> tuple[str, bool]:
    """Declared file path alias, returned verbatim (no strip or normalization)."""
    if args is None:
        return "", True
    values: list[str] = []
    for key in _FILE_KEYS:
        if key not in args:
            continue
        value = args[key]
        if not isinstance(value, str):
            return "", False
        values.append(value)
    if len(set(values)) > 1:
        return "", False  # conflicting aliases: ambiguous identity
    return (values[0] if values else ""), True


_NUMERIC_SELECTOR_KEYS = frozenset(
    {
        "offset",
        "limit",
        "start",
        "end",
        "start_line",
        "end_line",
        "line_start",
        "line_end",
        "line",
        "count",
        "head",
        "tail",
        "context",
        "context_lines",
        "around",
        "cursor",
        "page",
        "max_bytes",
        "maxBytes",
        "max_lines",
        "maxLines",
    }
)
_REF_SELECTOR_KEYS = frozenset(
    {"ref", "version", "rev", "commit", "sha", "since", "until", "before", "after"}
)
_RANGE_SELECTOR_KEYS = frozenset({"range", "lines"})
_SELECTOR_KEYS = _NUMERIC_SELECTOR_KEYS | _REF_SELECTOR_KEYS | _RANGE_SELECTOR_KEYS
# Keys whose name hints at result selection but which this decoder does not
# model. Their presence makes identity incomplete instead of guessing.
_UNKNOWN_SELECTOR_HINTS = (
    "offset",
    "limit",
    "range",
    "line",
    "start",
    "end",
    "ref",
    "version",
    "rev",
    "commit",
    "sha",
    "cursor",
    "page",
    "slice",
    "since",
    "until",
    "before",
    "after",
    "head",
    "tail",
)


def _extract_selectors(
    args: Mapping[str, object] | None,
) -> tuple[tuple[tuple[str, str], ...], bool]:
    """Semantic selectors with exact values; ``ok`` is False when malformed."""
    if args is None:
        return (), True
    selectors: list[tuple[str, str]] = []
    for key in sorted(args):
        if key not in _SELECTOR_KEYS:
            continue
        value = args[key]
        if key in _NUMERIC_SELECTOR_KEYS:
            valid = (isinstance(value, int) and not isinstance(value, bool)) or (
                isinstance(value, str) and value.isdigit()
            )
        elif key in _REF_SELECTOR_KEYS:
            valid = isinstance(value, str) and bool(value)
        else:  # range-like: [start, end] or "start-end"
            valid = (
                isinstance(value, (list, tuple))
                and len(value) == 2
                and all(isinstance(v, int) and not isinstance(v, bool) for v in value)
            ) or (isinstance(value, str) and bool(value))
        if not valid:
            return (), False
        selectors.append((key, json.dumps(value, sort_keys=True, ensure_ascii=False)))
    return tuple(selectors), True


def _has_unknown_selector_semantics(args: Mapping[str, object] | None) -> bool:
    if args is None:
        return False
    for key in args:
        if key in _SELECTOR_KEYS:
            continue
        lowered = key.lower()
        if any(hint in lowered for hint in _UNKNOWN_SELECTOR_HINTS):
            return True
    return False


def _classify_tool(name: str, command: str, file_path: str) -> ToolClass:
    lowered = name.strip().lower()
    if lowered in _EDIT_TOOLS:
        return "edit"
    if lowered in _READ_TOOLS:
        return "read"
    if lowered in _SEARCH_TOOLS or (command and _SEARCH_CMD.search(command)):
        return "search"
    if lowered in _SHELL_TOOLS or command:
        return "shell"
    if file_path and "read" in lowered:
        return "read"
    return "other"


def _make_tool_call(
    call_id: str, name: str, raw_args: object, *, turn_index: int = 0
) -> CanonicalToolCall:
    args, args_ok = _parse_args(raw_args)
    command, command_ok = _extract_command(args)
    file_path, path_ok = _extract_file_path(args)
    selectors, selectors_ok = _extract_selectors(args)
    identity_complete = (
        args_ok
        and command_ok
        and path_ok
        and selectors_ok
        and not _has_unknown_selector_semantics(args)
    )
    tool_class = _classify_tool(name, command, file_path)
    return CanonicalToolCall(
        call_id=call_id,
        name=name or "tool",
        command=command,
        file_path=file_path,
        tool_class=tool_class,
        turn_index=turn_index,
        identity_selectors=selectors,
        identity_complete=identity_complete,
    )


def _text_from_content(content: object) -> str:
    if isinstance(content, str):
        return content
    if isinstance(content, list):
        parts: list[str] = []
        for item in content:
            m = _as_mapping(item)
            if m is not None and m.get("type") in ("text", "input_text", "output_text"):
                txt = m.get("text")
                if isinstance(txt, str) and txt:
                    parts.append(txt)
        return "\n".join(parts)
    return ""


def _session_digest(protocol: ProtocolKind, anchor_items: Sequence[object]) -> str:
    hasher = hashlib.sha256()
    hasher.update(protocol.encode("utf-8"))
    for item in anchor_items[:2]:
        hasher.update(b"\0")
        hasher.update(_canonical(item).encode("utf-8"))
    return hasher.hexdigest()


def _recent_intents(user_texts: Sequence[str], assistant_texts: Sequence[str]) -> tuple[str, ...]:
    selected: list[str] = []
    if user_texts:
        selected.extend(user_texts[-2:])
    if assistant_texts:
        selected.append(assistant_texts[-1])
    return tuple(t for t in selected if t)


def decode_request(protocol: ProtocolKind, payload: Mapping[str, object]) -> CanonicalConversation:
    """Decode a supported API payload into the protocol-neutral IR."""
    if protocol == "chat_completions":
        return _decode_chat_completions(payload)
    if protocol == "responses":
        return _decode_responses(payload)
    if protocol == "anthropic_messages":
        return _decode_anthropic_messages(payload)
    raise ValueError(f"unsupported protocol: {protocol}")


def _decode_chat_completions(payload: Mapping[str, object]) -> CanonicalConversation:
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return CanonicalConversation(
            protocol="chat_completions",
            turns_count=0,
            recent_intent_texts=(),
            tool_calls=(),
            tool_results=(),
            protected_count=0,
            unsupported=("messages:missing_or_not_a_list",),
            session_key=_session_digest("chat_completions", ()),
        )
    calls_by_id: dict[str, CanonicalToolCall] = {}
    ordered_calls: list[CanonicalToolCall] = []
    tool_results: list[CanonicalToolResult] = []
    unsupported: list[str] = []
    user_texts: list[str] = []
    assistant_texts: list[str] = []
    first_system: object | None = None
    first_user: object | None = None
    first_user_slot_id = ""
    first_user_text = ""
    protected_count = 0
    current_turn = 0
    seen_assistant_or_tool = False

    for index, raw in enumerate(raw_messages):
        msg = _as_mapping(raw)
        if msg is None:
            protected_count += 1
            unsupported.append(f"message[{index}]:not_an_object")
            continue
        role = msg.get("role")
        if role in ("system", "developer") and first_system is None:
            first_system = msg
        elif role == "user" and first_user is None:
            first_user = msg
        if role == "assistant":
            if seen_assistant_or_tool:
                current_turn += 1
            seen_assistant_or_tool = True
            protected_count += 1
            text = _text_from_content(msg.get("content"))
            if text:
                assistant_texts.append(text)
            raw_calls = msg.get("tool_calls")
            if isinstance(raw_calls, list):
                for raw_call in raw_calls:
                    call_map = _as_mapping(raw_call)
                    if call_map is None:
                        continue
                    call_id = call_map.get("id")
                    fn = _as_mapping(call_map.get("function"))
                    if not isinstance(call_id, str) or not call_id or fn is None:
                        continue
                    name = fn.get("name")
                    tc = _make_tool_call(
                        call_id,
                        name if isinstance(name, str) and name else "tool",
                        fn.get("arguments"),
                        turn_index=current_turn,
                    )
                    calls_by_id[call_id] = tc
                    ordered_calls.append(tc)
        elif role == "tool":
            seen_assistant_or_tool = True
            content = msg.get("content")
            call_id = msg.get("tool_call_id")
            if not isinstance(content, str) or not content:
                protected_count += 1
                unsupported.append(f"message[{index}]:tool_content_not_text")
                continue
            if not isinstance(call_id, str) or not call_id:
                protected_count += 1
                unsupported.append(f"message[{index}]:tool_call_id_missing")
                continue
            tool_results.append(
                CanonicalToolResult(
                    slot_id=f"msg:{index}",
                    turn_index=current_turn,
                    call_id=call_id,
                    content=content,
                    origin=calls_by_id.get(call_id),
                )
            )
        else:
            if role == "user":
                if seen_assistant_or_tool:
                    current_turn += 1
                seen_assistant_or_tool = False
                text = _text_from_content(msg.get("content"))
                if text:
                    user_texts.append(text)
                    if not first_user_slot_id and isinstance(msg.get("content"), (str, list)):
                        first_user_slot_id = f"msg:{index}"
                        first_user_text = text
            protected_count += 1

    return CanonicalConversation(
        protocol="chat_completions",
        turns_count=current_turn + 1 if raw_messages else 0,
        recent_intent_texts=_recent_intents(user_texts, assistant_texts),
        tool_calls=tuple(ordered_calls),
        tool_results=tuple(tool_results),
        protected_count=protected_count,
        unsupported=tuple(unsupported),
        session_key=_session_digest(
            "chat_completions", [a for a in (first_system, first_user) if a is not None]
        ),
        first_user_slot_id=first_user_slot_id,
        first_user_text=first_user_text,
    )


def _decode_responses(payload: Mapping[str, object]) -> CanonicalConversation:
    raw_input = payload.get("input")
    if not isinstance(raw_input, list):
        return CanonicalConversation(
            protocol="responses",
            turns_count=0,
            recent_intent_texts=(),
            tool_calls=(),
            tool_results=(),
            protected_count=1 if payload.get("instructions") else 0,
            unsupported=("input:not_a_list",),
            session_key=_session_digest("responses", [payload.get("instructions") or ""]),
        )
    calls_by_id: dict[str, CanonicalToolCall] = {}
    ordered_calls: list[CanonicalToolCall] = []
    tool_results: list[CanonicalToolResult] = []
    unsupported: list[str] = []
    user_texts: list[str] = []
    assistant_texts: list[str] = []
    first_system: object | None = (
        payload["instructions"] if isinstance(payload.get("instructions"), str) else None
    )
    first_user: object | None = None
    first_user_slot_id = ""
    first_user_text = ""
    protected_count = 0
    current_turn = 0
    prev_was_output = False
    seen_assistant_or_tool = False

    for index, raw in enumerate(raw_input):
        item = _as_mapping(raw)
        if item is None:
            protected_count += 1
            unsupported.append(f"input[{index}]:not_an_object")
            continue
        item_type = item.get("type")
        role = item.get("role")
        if item_type == "function_call":
            if prev_was_output:
                current_turn += 1
                prev_was_output = False
            seen_assistant_or_tool = True
            protected_count += 1
            call_id = item.get("call_id") or item.get("id")
            name = item.get("name")
            if isinstance(call_id, str) and call_id:
                tc = _make_tool_call(
                    call_id,
                    name if isinstance(name, str) and name else "tool",
                    item.get("arguments"),
                    turn_index=current_turn,
                )
                calls_by_id[call_id] = tc
                ordered_calls.append(tc)
        elif item_type == "function_call_output":
            seen_assistant_or_tool = True
            prev_was_output = True
            call_id = item.get("call_id")
            output = item.get("output")
            if not isinstance(output, str) or not output:
                protected_count += 1
                unsupported.append(f"input[{index}]:output_not_text")
                continue
            if not isinstance(call_id, str) or not call_id:
                protected_count += 1
                unsupported.append(f"input[{index}]:call_id_missing")
                continue
            tool_results.append(
                CanonicalToolResult(
                    slot_id=f"input:{index}",
                    turn_index=current_turn,
                    call_id=call_id,
                    content=output,
                    origin=calls_by_id.get(call_id),
                )
            )
        else:
            protected_count += 1
            text = _text_from_content(item.get("content"))
            if role == "user":
                if first_user is None:
                    first_user = item
                if seen_assistant_or_tool:
                    current_turn += 1
                seen_assistant_or_tool = False
                prev_was_output = False
                if text:
                    user_texts.append(text)
                    if not first_user_slot_id and isinstance(item.get("content"), (str, list)):
                        first_user_slot_id = f"input:{index}"
                        first_user_text = text
            elif role in ("system", "developer") and first_system is None:
                first_system = item
            elif role == "assistant":
                if prev_was_output:
                    current_turn += 1
                    prev_was_output = False
                seen_assistant_or_tool = True
                if text:
                    assistant_texts.append(text)

    return CanonicalConversation(
        protocol="responses",
        turns_count=current_turn + 1 if raw_input else 0,
        recent_intent_texts=_recent_intents(user_texts, assistant_texts),
        tool_calls=tuple(ordered_calls),
        tool_results=tuple(tool_results),
        protected_count=protected_count,
        unsupported=tuple(unsupported),
        session_key=_session_digest(
            "responses", [a for a in (first_system, first_user) if a is not None]
        ),
        first_user_slot_id=first_user_slot_id,
        first_user_text=first_user_text,
    )


def _anthropic_tool_result_text(content: object) -> str | None:
    if isinstance(content, str):
        return content if content else None
    if isinstance(content, list) and len(content) == 1:
        blk = _as_mapping(content[0])
        if blk is not None and blk.get("type") == "text":
            txt = blk.get("text")
            if isinstance(txt, str) and txt:
                return txt
    return None


def _decode_anthropic_messages(payload: Mapping[str, object]) -> CanonicalConversation:
    raw_messages = payload.get("messages")
    if not isinstance(raw_messages, list):
        return CanonicalConversation(
            protocol="anthropic_messages",
            turns_count=0,
            recent_intent_texts=(),
            tool_calls=(),
            tool_results=(),
            protected_count=1 if payload.get("system") else 0,
            unsupported=("messages:missing_or_not_a_list",),
            session_key=_session_digest("anthropic_messages", [payload.get("system") or ""]),
        )
    calls_by_id: dict[str, CanonicalToolCall] = {}
    ordered_calls: list[CanonicalToolCall] = []
    tool_results: list[CanonicalToolResult] = []
    unsupported: list[str] = []
    user_texts: list[str] = []
    assistant_texts: list[str] = []
    first_system: object | None = payload.get("system")
    first_user: object | None = None
    first_user_slot_id = ""
    first_user_text = ""
    protected_count = 0
    current_turn = 0
    seen_assistant_or_tool = False

    for index, raw in enumerate(raw_messages):
        msg = _as_mapping(raw)
        if msg is None:
            protected_count += 1
            unsupported.append(f"message[{index}]:not_an_object")
            continue
        role = msg.get("role")
        content = msg.get("content")
        if role == "assistant":
            if seen_assistant_or_tool:
                current_turn += 1
            seen_assistant_or_tool = True
            protected_count += 1
            text = _text_from_content(content)
            if text:
                assistant_texts.append(text)
            if isinstance(content, list):
                for blk_raw in content:
                    blk = _as_mapping(blk_raw)
                    if blk is not None and blk.get("type") == "tool_use":
                        call_id = blk.get("id")
                        name = blk.get("name")
                        if isinstance(call_id, str) and call_id:
                            tc = _make_tool_call(
                                call_id,
                                name if isinstance(name, str) and name else "tool",
                                blk.get("input"),
                                turn_index=current_turn,
                            )
                            calls_by_id[call_id] = tc
                            ordered_calls.append(tc)
        elif role == "user":
            if isinstance(content, list):
                has_tool_result = False
                has_user_text = False
                for bidx, blk_raw in enumerate(content):
                    blk = _as_mapping(blk_raw)
                    if blk is not None and blk.get("type") == "tool_result":
                        has_tool_result = True
                        call_id = blk.get("tool_use_id")
                        txt = _anthropic_tool_result_text(blk.get("content"))
                        if txt is None:
                            protected_count += 1
                            unsupported.append(f"message[{index}].content[{bidx}]:not_text")
                            continue
                        if not isinstance(call_id, str) or not call_id:
                            protected_count += 1
                            unsupported.append(
                                f"message[{index}].content[{bidx}]:tool_use_id_missing"
                            )
                            continue
                        tool_results.append(
                            CanonicalToolResult(
                                slot_id=f"msg:{index}:blk:{bidx}",
                                turn_index=current_turn,
                                call_id=call_id,
                                content=txt,
                                origin=calls_by_id.get(call_id),
                            )
                        )
                    elif blk is not None and blk.get("type") == "text":
                        t = blk.get("text")
                        if isinstance(t, str) and t:
                            has_user_text = True
                            user_texts.append(t)
                        protected_count += 1
                    else:
                        protected_count += 1
                if has_tool_result:
                    seen_assistant_or_tool = True
                elif has_user_text:
                    if first_user is None:
                        first_user = msg
                    if seen_assistant_or_tool:
                        current_turn += 1
                    seen_assistant_or_tool = False
                    if not first_user_slot_id:
                        joined = _text_from_content(content)
                        if joined:
                            first_user_slot_id = f"msg:{index}"
                            first_user_text = joined
            else:
                if first_user is None:
                    first_user = msg
                if seen_assistant_or_tool:
                    current_turn += 1
                seen_assistant_or_tool = False
                protected_count += 1
                if isinstance(content, str) and content:
                    user_texts.append(content)
                    if not first_user_slot_id:
                        first_user_slot_id = f"msg:{index}"
                        first_user_text = content
        else:
            protected_count += 1

    return CanonicalConversation(
        protocol="anthropic_messages",
        turns_count=current_turn + 1 if raw_messages else 0,
        recent_intent_texts=_recent_intents(user_texts, assistant_texts),
        tool_calls=tuple(ordered_calls),
        tool_results=tuple(tool_results),
        protected_count=protected_count,
        unsupported=tuple(unsupported),
        session_key=_session_digest(
            "anthropic_messages", [a for a in (first_system, first_user) if a is not None]
        ),
        first_user_slot_id=first_user_slot_id,
        first_user_text=first_user_text,
    )


def apply_patches(
    protocol: ProtocolKind,
    payload: Mapping[str, object],
    patches: Mapping[str, str],
) -> dict[str, Any]:
    """Return a deep copy of ``payload`` with ONLY ``patches`` applied to tool-result slots."""
    out: dict[str, Any] = copy.deepcopy(dict(payload))
    if not patches:
        return out
    if protocol == "chat_completions":
        msgs = out.get("messages")
        if isinstance(msgs, list):
            for slot_id, replacement in patches.items():
                if not slot_id.startswith("msg:"):
                    raise ValueError(f"invalid chat_completions slot: {slot_id}")
                idx = int(slot_id.split(":", 1)[1])
                msgs[idx]["content"] = replacement
        return out
    if protocol == "responses":
        items = out.get("input")
        if isinstance(items, list):
            for slot_id, replacement in patches.items():
                if not slot_id.startswith("input:"):
                    raise ValueError(f"invalid responses slot: {slot_id}")
                idx = int(slot_id.split(":", 1)[1])
                items[idx]["output"] = replacement
        return out
    if protocol == "anthropic_messages":
        msgs = out.get("messages")
        if isinstance(msgs, list):
            for slot_id, replacement in patches.items():
                parts = slot_id.split(":")
                if len(parts) != 4 or parts[0] != "msg" or parts[2] != "blk":
                    raise ValueError(f"invalid anthropic_messages slot: {slot_id}")
                idx, bidx = int(parts[1]), int(parts[3])
                block = msgs[idx]["content"][bidx]
                if isinstance(block.get("content"), list):
                    block["content"][0]["text"] = replacement
                else:
                    block["content"] = replacement
        return out
    raise ValueError(f"unsupported protocol: {protocol}")


def verify_protocol_request(
    protocol: ProtocolKind,
    before: Mapping[str, object],
    after: Mapping[str, object],
    patched_slots: frozenset[str],
) -> IntegrityResult:
    """Independent integrity verification across all supported wire protocols."""
    if set(before) != set(after):
        return IntegrityResult(False, "top_level_keys_changed")
    container_key = "input" if protocol == "responses" else "messages"
    for key in before:
        if key == container_key:
            continue
        if _canonical(before[key]) != _canonical(after[key]):
            return IntegrityResult(False, f"top_level_field_changed:{key}")

    raw_before_list = before.get(container_key)
    raw_after_list = after.get(container_key)
    if not isinstance(raw_before_list, list) or not isinstance(raw_after_list, list):
        return IntegrityResult(False, f"{container_key}_not_a_list")
    if len(raw_before_list) != len(raw_after_list):
        return IntegrityResult(False, "container_length_changed")

    if protocol == "chat_completions":
        return _verify_chat_completions(raw_before_list, raw_after_list, patched_slots)
    if protocol == "responses":
        return _verify_responses(raw_before_list, raw_after_list, patched_slots)
    if protocol == "anthropic_messages":
        return _verify_anthropic(raw_before_list, raw_after_list, patched_slots)
    return IntegrityResult(False, f"unsupported_protocol:{protocol}")


def _verify_chat_completions(
    before_list: list[object], after_list: list[object], patched_slots: frozenset[str]
) -> IntegrityResult:
    for idx, (rb, ra) in enumerate(zip(before_list, after_list, strict=True)):
        slot = f"msg:{idx}"
        if slot not in patched_slots:
            if _canonical(rb) != _canonical(ra):
                return IntegrityResult(False, f"unauthorized_message_changed:{idx}")
            continue
        mb, ma = _as_mapping(rb), _as_mapping(ra)
        if mb is None or ma is None:
            return IntegrityResult(False, f"message_shape_invalid:{idx}")
        if mb.get("role") != "tool" or ma.get("role") != "tool":
            return IntegrityResult(False, f"non_tool_message_transformed:{idx}")
        if set(mb) != set(ma):
            return IntegrityResult(False, f"tool_message_fields_changed:{idx}")
        for k in mb:
            if k != "content" and mb.get(k) != ma.get(k):
                return IntegrityResult(False, f"tool_identity_changed:{idx}:{k}")
        cb, ca = mb.get("content"), ma.get("content")
        if not isinstance(ca, str) or not is_already_transformed(ca):
            return IntegrityResult(False, f"unmarked_transform:{idx}")
        if cb == ca:
            return IntegrityResult(False, f"transform_without_reduction:{idx}")
    return IntegrityResult(True)


def _verify_responses(
    before_list: list[object], after_list: list[object], patched_slots: frozenset[str]
) -> IntegrityResult:
    for idx, (rb, ra) in enumerate(zip(before_list, after_list, strict=True)):
        slot = f"input:{idx}"
        if slot not in patched_slots:
            if _canonical(rb) != _canonical(ra):
                return IntegrityResult(False, f"unauthorized_input_changed:{idx}")
            continue
        ib, ia = _as_mapping(rb), _as_mapping(ra)
        if ib is None or ia is None:
            return IntegrityResult(False, f"input_shape_invalid:{idx}")
        if ib.get("type") != "function_call_output" or ia.get("type") != "function_call_output":
            return IntegrityResult(False, f"non_tool_output_transformed:{idx}")
        if set(ib) != set(ia):
            return IntegrityResult(False, f"tool_output_fields_changed:{idx}")
        for k in ib:
            if k != "output" and ib.get(k) != ia.get(k):
                return IntegrityResult(False, f"tool_identity_changed:{idx}:{k}")
        ob, oa = ib.get("output"), ia.get("output")
        if not isinstance(oa, str) or not is_already_transformed(oa):
            return IntegrityResult(False, f"unmarked_transform:{idx}")
        if ob == oa:
            return IntegrityResult(False, f"transform_without_reduction:{idx}")
    return IntegrityResult(True)


def _verify_anthropic(
    before_list: list[object], after_list: list[object], patched_slots: frozenset[str]
) -> IntegrityResult:
    by_msg: dict[int, set[int]] = {}
    for slot in patched_slots:
        parts = slot.split(":")
        if len(parts) != 4 or parts[0] != "msg" or parts[2] != "blk":
            return IntegrityResult(False, f"invalid_slot:{slot}")
        by_msg.setdefault(int(parts[1]), set()).add(int(parts[3]))

    for idx, (rb, ra) in enumerate(zip(before_list, after_list, strict=True)):
        if idx not in by_msg:
            if _canonical(rb) != _canonical(ra):
                return IntegrityResult(False, f"unauthorized_message_changed:{idx}")
            continue
        mb, ma = _as_mapping(rb), _as_mapping(ra)
        if mb is None or ma is None or mb.get("role") != "user" or ma.get("role") != "user":
            return IntegrityResult(False, f"invalid_anthropic_tool_container:{idx}")
        if set(mb) != set(ma):
            return IntegrityResult(False, f"message_fields_changed:{idx}")
        cb_list, ca_list = mb.get("content"), ma.get("content")
        if (
            not isinstance(cb_list, list)
            or not isinstance(ca_list, list)
            or len(cb_list) != len(ca_list)
        ):
            return IntegrityResult(False, f"content_blocks_changed:{idx}")
        patched_blocks = by_msg[idx]
        for bidx, (bb_raw, ba_raw) in enumerate(zip(cb_list, ca_list, strict=True)):
            if bidx not in patched_blocks:
                if _canonical(bb_raw) != _canonical(ba_raw):
                    return IntegrityResult(False, f"unauthorized_block_changed:{idx}:{bidx}")
                continue
            bb, ba = _as_mapping(bb_raw), _as_mapping(ba_raw)
            if (
                bb is None
                or ba is None
                or bb.get("type") != "tool_result"
                or ba.get("type") != "tool_result"
            ):
                return IntegrityResult(False, f"non_tool_result_transformed:{idx}:{bidx}")
            if set(bb) != set(ba):
                return IntegrityResult(False, f"tool_result_fields_changed:{idx}:{bidx}")
            for k in bb:
                if k != "content" and bb.get(k) != ba.get(k):
                    return IntegrityResult(False, f"tool_result_identity_changed:{idx}:{bidx}:{k}")
            tb = _anthropic_tool_result_text(bb.get("content"))
            ta = _anthropic_tool_result_text(ba.get("content"))
            if ta is None or not is_already_transformed(ta):
                return IntegrityResult(False, f"unmarked_transform:{idx}:{bidx}")
            if tb == ta:
                return IntegrityResult(False, f"transform_without_reduction:{idx}:{bidx}")
    return IntegrityResult(True)


_READ_BEFORE_EDIT_RE = re.compile(
    r"\b(?:must|need to|required to)\b[^.\n;]{0,90}\b(?:read|view)\b[^.\n;]{0,60}"
    r"\bbefore\b[^.\n;]{0,40}\b(?:edit|writ|overwrit|modif)[^.\n;]*"
    r"|\b(?:read|view)\b[^.\n;]{0,50}\bbefore\b[^.\n;]{0,40}"
    r"\b(?:edit|writ|overwrit|modif)[^.\n;]*",
    re.IGNORECASE,
)
_HARD_PRECONDITION_RE = re.compile(
    r"\bmust\b[^.\n;]{0,70}\b(before|absolute|unique|exact|exist)[^.\n;]*",
    re.IGNORECASE,
)


def _compact_prose(text: str, *, max_chars: int) -> str:
    collapsed = " ".join(text.split())
    if len(collapsed) <= max_chars:
        return collapsed
    # Keep up to the first sentence if concise, otherwise hard-cap cleanly.
    sentence_end = collapsed.find(". ")
    if 24 <= sentence_end <= max_chars - 1:
        return collapsed[: sentence_end + 1]
    return collapsed[: max_chars - 3].rstrip() + "..."


def _extract_precondition_hint(original: str, compacted: str) -> str:
    """Preserve a hard operational precondition (e.g. read-before-edit) lost to truncation."""
    collapsed = " ".join(original.split())
    comp_low = compacted.lower()
    read_edit = _READ_BEFORE_EDIT_RE.search(collapsed)
    if read_edit:
        if not (("read" in comp_low or "view" in comp_low) and "before" in comp_low):
            return _compact_prose(read_edit.group(0), max_chars=88)
        return ""
    hard = _HARD_PRECONDITION_RE.search(collapsed)
    if hard:
        keyword = hard.group(1).lower()
        if "before" not in comp_low and keyword not in comp_low:
            return _compact_prose(hard.group(0), max_chars=88)
    return ""


def _compact_tool_description(desc: str, *, max_chars: int) -> str:
    base = _compact_prose(desc, max_chars=max_chars)
    hint = _extract_precondition_hint(desc, base)
    if hint and len(base) + len(hint) + 3 < len(desc):
        return f"{base} ({hint})"
    return base


_SCHEMA_DECORATIVE_KEYS = frozenset(
    {"description", "examples", "$schema", "additionalInfo", "title"}
)
_SCHEMA_STRIP_AGGRESSIVE = frozenset({"examples", "$schema", "additionalInfo", "title"})
_TAUTOLOGY_FILLER = frozenset({"the", "a", "an", "to", "of", "for", "in", "on", "this", "that"})
_ULTRA_SELF_EXPLANATORY_PARAMS = frozenset(
    {
        "path",
        "filepath",
        "file_path",
        "command",
        "content",
        "pattern",
        "oldstring",
        "newstring",
        "replaceall",
        "offset",
        "limit",
        "workdir",
        "timeout",
        "include",
        "description",
        "ref",
        "query",
    }
)
_ULTRA_KEEP_HINT_RE = re.compile(r"\b(must|only|enum|regex|format|required)\b", re.IGNORECASE)
_PRUNABLE_TOOL_KEYWORDS: dict[str, tuple[str, ...]] = {
    "question": ("ask me", "clarify", "interview", "question"),
    "ask_user": ("ask me", "clarify", "interview", "question"),
    "ask_question": ("ask me", "clarify", "interview", "question"),
    "webfetch": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "web_fetch": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "fetch_url": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "websearch": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "web_search": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "search_web": (
        "http://",
        "https://",
        "url",
        "web",
        "website",
        "internet",
        "online",
        "fetch",
        "download",
    ),
    "subagent": ("subagent", "delegate", "parallel"),
    "task": ("subagent", "delegate", "parallel"),
    "dispatch_agent": ("subagent", "delegate", "parallel"),
    "skill": ("skill",),
    "load_skill": ("skill",),
    "todowrite": ("todo", "checklist"),
    "todo_write": ("todo", "checklist"),
    "todoread": ("todo", "checklist"),
    "todo_read": ("todo", "checklist"),
}


def _is_tautological_param_desc(param_name: str, desc: str) -> bool:
    if not param_name or len(desc) > 48:
        return False
    name_tokens = {
        tok.lower() for tok in re.findall(r"[A-Z]?[a-z]+|[A-Z]+(?=[A-Z]|$)|\d+", param_name) if tok
    }
    if not name_tokens:
        return False
    words = [w.lower() for w in re.findall(r"[A-Za-z0-9]+", desc)]
    if not words or len(words) > 5:
        return False
    informative = [w for w in words if w not in _TAUTOLOGY_FILLER]
    return bool(informative) and all(
        w in name_tokens or w.rstrip("s") in name_tokens for w in informative
    )


def _is_ultra_droppable_param_desc(param_name: str, desc: str) -> bool:
    if not param_name:
        return False
    return param_name.lower() in _ULTRA_SELF_EXPLANATORY_PARAMS and not _ULTRA_KEEP_HINT_RE.search(
        desc
    )


def _compact_schema_node(
    node: object,
    *,
    max_param_desc_chars: int,
    aggressive: bool = False,
    ultra: bool = False,
    param_name: str = "",
) -> object:
    if isinstance(node, list):
        return [
            _compact_schema_node(
                x,
                max_param_desc_chars=max_param_desc_chars,
                aggressive=aggressive,
                ultra=ultra,
            )
            for x in node
        ]
    if not isinstance(node, dict):
        return node
    out: dict[str, Any] = {}
    for k, v in node.items():
        if (aggressive or ultra) and k in _SCHEMA_STRIP_AGGRESSIVE:
            continue
        if k == "description" and isinstance(v, str):
            if (aggressive or ultra) and _is_tautological_param_desc(param_name, v):
                continue
            if ultra and _is_ultra_droppable_param_desc(param_name, v):
                continue
            out[k] = _compact_prose(v, max_chars=max_param_desc_chars)
        elif k == "properties" and isinstance(v, dict):
            out[k] = {
                prop_k: _compact_schema_node(
                    prop_v,
                    max_param_desc_chars=max_param_desc_chars,
                    aggressive=aggressive,
                    ultra=ultra,
                    param_name=str(prop_k),
                )
                for prop_k, prop_v in v.items()
            }
        else:
            out[k] = _compact_schema_node(
                v,
                max_param_desc_chars=max_param_desc_chars,
                aggressive=aggressive,
                ultra=ultra,
            )
    return out


_DEDICATED_SHELL_TOOLS = frozenset({"bash", "shell", "sh", "run_command", "terminal"})
_CODE_MODE_KEYWORDS = (
    "code mode",
    "worktree",
    "cron",
    "schedule",
    "remind",
    "generate_image",
    "generate_video",
    "classify",
    "session.move",
)
_CODE_MODE_SECTION_RE = re.compile(
    r"(?ms)(?:^|\n)# Code Mode\b.*?"
    r"(?=\n(?:# [^#\n]|Skills provide specialized instructions|"
    r"<available_skills>|Today's date:|Here is some useful information|<env>)|\Z)"
)
_WORKTREE_HINT_RE = re.compile(
    r"(?m)^When you create a worktree\b[^\n]*tools\.opencode\.session\.move[^\n]*(?:\n|$)"
)
_SKILLS_SECTION_RE = re.compile(
    r"(?ms)(?:^|\n)Skills provide specialized instructions.*?</available_skills>\s*"
)
_AVAILABLE_SKILLS_RE = re.compile(r"(?s)(?:^|\n)<available_skills>.*?</available_skills>\s*")


def _tool_entry_name(protocol: ProtocolKind, item: object) -> str:
    m = _as_mapping(item)
    if m is None:
        return ""
    if protocol == "chat_completions":
        fn = _as_mapping(m.get("function"))
        name = fn.get("name") if fn is not None else None
        return name if isinstance(name, str) else ""
    name = m.get("name")
    return name if isinstance(name, str) else ""


def _tool_entry_description(protocol: ProtocolKind, item: object) -> str:
    m = _as_mapping(item)
    if m is None:
        return ""
    if protocol == "chat_completions":
        fn = _as_mapping(m.get("function"))
        desc = fn.get("description") if fn is not None else None
        return desc if isinstance(desc, str) else ""
    desc = m.get("description")
    return desc if isinstance(desc, str) else ""


def _is_prunable_code_mode_execute(
    protocol: ProtocolKind,
    item: object,
    all_tool_names_lower: frozenset[str],
) -> bool:
    name = _tool_entry_name(protocol, item).strip().lower()
    if name != "execute":
        return False
    if not (all_tool_names_lower & _DEDICATED_SHELL_TOOLS):
        return False
    desc_low = _tool_entry_description(protocol, item).lower()
    return "code mode" in desc_low or "javascript" in desc_low


def _should_keep_prunable_tool(
    tool_name: str,
    *,
    user_text_lower: str,
    called_lower: frozenset[str],
) -> bool:
    low = tool_name.strip().lower()
    if low not in _PRUNABLE_TOOL_KEYWORDS:
        return True
    if "recover" in low or "terse" in low or low in called_lower:
        return True
    if low in user_text_lower:
        return True
    keywords = _PRUNABLE_TOOL_KEYWORDS[low]
    return any(kw in user_text_lower for kw in keywords)


def prune_unused_tools(
    protocol: ProtocolKind,
    payload: Mapping[str, object],
    *,
    user_text: str,
    called_tools: frozenset[str] = frozenset(),
    pinned_keep: frozenset[str] | None = None,
) -> tuple[list[dict[str, Any]] | None, int, frozenset[str]]:
    """Deterministically prune unused non-coding tools while pinning across turns for KV stability.

    Hard guarantees:
    - Coding tools (read/edit/write/bash/shell/grep/glob), Terse/recovery tools,
      standalone/shell `execute` tools, and any previously called tool are NEVER pruned.
    - OpenCode Code Mode `execute` is pruned only when a dedicated shell tool
      co-exists and its description declares Code Mode / JavaScript execution.
    - Non-coding tools in ``_PRUNABLE_TOOL_KEYWORDS`` (web/question/subagent/skill/todo)
      are kept if the Turn-0 prompt hints at them, or if they appeared in ``pinned_keep``.
    """
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        return None, 0, frozenset()
    names: list[str] = []
    for raw in raw_tools:
        name = _tool_entry_name(protocol, raw)
        if not name:
            return None, 0, frozenset()
        names.append(name)

    names_lower = frozenset(n.strip().lower() for n in names)
    user_lower = user_text.lower()
    called_lower = frozenset(c.strip().lower() for c in called_tools if c)
    kept_items: list[dict[str, Any]] = []
    kept_names: set[str] = set()
    for raw, name in zip(raw_tools, names, strict=True):
        if not isinstance(raw, dict):
            return None, 0, frozenset()
        low = name.strip().lower()
        is_code_mode_exec = _is_prunable_code_mode_execute(protocol, raw, names_lower)
        if pinned_keep is not None:
            if is_code_mode_exec:
                keep = name in pinned_keep or low in called_lower
            else:
                keep = (
                    name in pinned_keep
                    or low in called_lower
                    or low not in _PRUNABLE_TOOL_KEYWORDS
                    or "recover" in low
                    or "terse" in low
                )
        elif is_code_mode_exec:
            keep = low in called_lower or any(kw in user_lower for kw in _CODE_MODE_KEYWORDS)
        else:
            keep = _should_keep_prunable_tool(
                name, user_text_lower=user_lower, called_lower=called_lower
            )
        if keep:
            kept_items.append(copy.deepcopy(raw))
            kept_names.add(name)

    if not kept_items or len(kept_items) == len(raw_tools):
        return None, 0, frozenset(names)
    pruned_count = len(raw_tools) - len(kept_items)
    return kept_items, pruned_count, frozenset(kept_names)


def _trim_system_text(text: str, *, pruned_lower: frozenset[str]) -> str:
    trimmed = text
    if pruned_lower & {"skill", "load_skill"}:
        updated = _SKILLS_SECTION_RE.sub("\n", trimmed)
        if updated == trimmed:
            updated = _AVAILABLE_SKILLS_RE.sub("\n", trimmed)
        trimmed = updated
    if "execute" in pruned_lower:
        trimmed = _CODE_MODE_SECTION_RE.sub("\n", trimmed)
        trimmed = _WORKTREE_HINT_RE.sub("", trimmed)
    trimmed = re.sub(r"\n{3,}", "\n\n", trimmed).strip()
    if not trimmed or len(trimmed) >= len(text):
        return text
    return trimmed


def _verify_system_trim_subset(before_text: str, after_text: str) -> bool:
    """Strictly verify zero injection: every surviving non-empty line came verbatim from before."""
    if not after_text.strip() or len(after_text) >= len(before_text):
        return False
    before_lines = {ln.strip() for ln in before_text.splitlines() if ln.strip()}
    after_lines = [ln.strip() for ln in after_text.splitlines() if ln.strip()]
    return bool(after_lines) and all(ln in before_lines for ln in after_lines)


def trim_system_for_pruned_tools(
    protocol: ProtocolKind,
    payload: Mapping[str, object],
    *,
    pruned_tool_names: frozenset[str],
) -> tuple[object | None, int]:
    """Opt-in removal of dead documentation blocks in ``system`` for actually pruned tools."""
    if not pruned_tool_names:
        return None, 0
    pruned_lower = frozenset(n.strip().lower() for n in pruned_tool_names if n)
    if protocol == "chat_completions":
        raw_msgs = payload.get("messages")
        if not isinstance(raw_msgs, list):
            return None, 0
        patches: dict[int, str] = {}
        saved = 0
        for idx, raw in enumerate(raw_msgs):
            msg = _as_mapping(raw)
            if msg is None or msg.get("role") != "system":
                continue
            content = msg.get("content")
            if isinstance(content, str) and content:
                trimmed = _trim_system_text(content, pruned_lower=pruned_lower)
                if trimmed != content and _verify_system_trim_subset(content, trimmed):
                    patches[idx] = trimmed
                    saved += len(content.encode("utf-8")) - len(trimmed.encode("utf-8"))
        return (patches, saved) if saved > 0 else (None, 0)
    if protocol == "responses":
        inst = payload.get("instructions")
        if isinstance(inst, str) and inst:
            trimmed = _trim_system_text(inst, pruned_lower=pruned_lower)
            if trimmed != inst and _verify_system_trim_subset(inst, trimmed):
                return trimmed, len(inst.encode("utf-8")) - len(trimmed.encode("utf-8"))
        return None, 0
    if protocol == "anthropic_messages":
        sys_val = payload.get("system")
        if isinstance(sys_val, str) and sys_val:
            trimmed = _trim_system_text(sys_val, pruned_lower=pruned_lower)
            if trimmed != sys_val and _verify_system_trim_subset(sys_val, trimmed):
                return trimmed, len(sys_val.encode("utf-8")) - len(trimmed.encode("utf-8"))
        elif isinstance(sys_val, list):
            out_blocks: list[object] = []
            saved = 0
            for raw_blk in sys_val:
                blk = _as_mapping(raw_blk)
                if (
                    blk is not None
                    and blk.get("type") == "text"
                    and isinstance(blk.get("text"), str)
                ):
                    orig = str(blk["text"])
                    trimmed = _trim_system_text(orig, pruned_lower=pruned_lower)
                    if trimmed != orig and _verify_system_trim_subset(orig, trimmed):
                        out_blocks.append({**dict(blk), "text": trimmed})
                        saved += len(orig.encode("utf-8")) - len(trimmed.encode("utf-8"))
                        continue
                out_blocks.append(copy.deepcopy(raw_blk))
            return (out_blocks, saved) if saved > 0 else (None, 0)
    return None, 0


def compact_tool_schemas(
    protocol: ProtocolKind,
    payload: Mapping[str, object],
    *,
    max_desc_chars: int = 140,
    max_param_desc_chars: int = 72,
    aggressive: bool = False,
    ultra: bool = False,
) -> tuple[list[dict[str, Any]] | None, int]:
    """Losslessly compact prose descriptions in ``tools[]``, preserving exact contracts."""
    if ultra:
        aggressive = True
        max_desc_chars = min(max_desc_chars, 48)
        max_param_desc_chars = min(max_param_desc_chars, 24)
    elif aggressive:
        max_desc_chars = min(max_desc_chars, 72)
        max_param_desc_chars = min(max_param_desc_chars, 36)
    raw_tools = payload.get("tools")
    if not isinstance(raw_tools, list) or not raw_tools:
        return None, 0
    compacted: list[dict[str, Any]] = []
    for raw in raw_tools:
        if not isinstance(raw, dict):
            return None, 0
        item = copy.deepcopy(raw)
        if protocol == "chat_completions":
            fn = item.get("function")
            if isinstance(fn, dict):
                if isinstance(fn.get("description"), str):
                    fn["description"] = _compact_tool_description(
                        fn["description"], max_chars=max_desc_chars
                    )
                if "parameters" in fn:
                    fn["parameters"] = _compact_schema_node(
                        fn["parameters"],
                        max_param_desc_chars=max_param_desc_chars,
                        aggressive=aggressive,
                        ultra=ultra,
                    )
        elif protocol == "responses":
            if isinstance(item.get("description"), str):
                item["description"] = _compact_tool_description(
                    item["description"], max_chars=max_desc_chars
                )
            if "parameters" in item:
                item["parameters"] = _compact_schema_node(
                    item["parameters"],
                    max_param_desc_chars=max_param_desc_chars,
                    aggressive=aggressive,
                    ultra=ultra,
                )
        elif protocol == "anthropic_messages":
            if isinstance(item.get("description"), str):
                item["description"] = _compact_tool_description(
                    item["description"], max_chars=max_desc_chars
                )
            if "input_schema" in item:
                item["input_schema"] = _compact_schema_node(
                    item["input_schema"],
                    max_param_desc_chars=max_param_desc_chars,
                    aggressive=aggressive,
                    ultra=ultra,
                )
        compacted.append(item)
    orig_bytes = len(
        json.dumps(raw_tools, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    new_bytes = len(
        json.dumps(compacted, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    )
    saved = orig_bytes - new_bytes
    if saved <= 0:
        return None, 0
    return compacted, saved


def _strip_schema_descriptions(node: object) -> object:
    if isinstance(node, list):
        return [_strip_schema_descriptions(x) for x in node]
    if isinstance(node, dict):
        return {
            k: _strip_schema_descriptions(v)
            for k, v in node.items()
            if k not in _SCHEMA_DECORATIVE_KEYS
        }
    return node


def _verify_tools_contract(
    before_tools: object,
    after_tools: object,
    *,
    protocol: ProtocolKind = "chat_completions",
    allow_pruning: bool = False,
    protected_tool_names: frozenset[str] = frozenset(),
) -> IntegrityResult:
    if not isinstance(before_tools, list) or not isinstance(after_tools, list):
        return IntegrityResult(False, "tools_not_a_list")
    if not allow_pruning:
        if len(before_tools) != len(after_tools):
            return IntegrityResult(False, "tools_count_changed")
        if _canonical(_strip_schema_descriptions(before_tools)) != _canonical(
            _strip_schema_descriptions(after_tools)
        ):
            return IntegrityResult(False, "tool_schema_contract_changed")
        return IntegrityResult(True)

    if not after_tools or len(after_tools) > len(before_tools):
        return IntegrityResult(False, "invalid_pruned_tools_count")
    before_by_name: dict[str, object] = {}
    for raw in before_tools:
        name = _tool_entry_name(protocol, raw)
        if not name or name in before_by_name:
            return IntegrityResult(False, "invalid_before_tool_names")
        before_by_name[name] = raw

    seen_after: set[str] = set()
    for raw in after_tools:
        name = _tool_entry_name(protocol, raw)
        if not name or name in seen_after or name not in before_by_name:
            return IntegrityResult(False, f"invalid_after_tool:{name}")
        seen_after.add(name)
        if _canonical(_strip_schema_descriptions(before_by_name[name])) != _canonical(
            _strip_schema_descriptions(raw)
        ):
            return IntegrityResult(False, f"tool_schema_contract_changed:{name}")

    removed = set(before_by_name) - seen_after
    before_names_lower = frozenset(n.strip().lower() for n in before_by_name)
    after_names_lower = frozenset(n.strip().lower() for n in seen_after)
    for name in removed:
        low = name.strip().lower()
        if low == "execute":
            if (
                name in protected_tool_names
                or not (after_names_lower & _DEDICATED_SHELL_TOOLS)
                or not _is_prunable_code_mode_execute(
                    protocol, before_by_name[name], before_names_lower
                )
            ):
                return IntegrityResult(False, f"protected_tool_pruned:{name}")
            continue
        if (
            name in protected_tool_names
            or "recover" in low
            or "terse" in low
            or low not in _PRUNABLE_TOOL_KEYWORDS
        ):
            return IntegrityResult(False, f"protected_tool_pruned:{name}")
    return IntegrityResult(True)


_CACHEABLE_BLOCK_TYPES = frozenset({"text", "tool_result", "tool_use", "image", "document"})


def _count_cache_controls(value: object) -> int:
    if isinstance(value, Mapping):
        total = 1 if "cache_control" in value else 0
        for k, v in value.items():
            if k != "cache_control":
                total += _count_cache_controls(v)
        return total
    if isinstance(value, list):
        return sum(_count_cache_controls(x) for x in value)
    return 0


def apply_anthropic_cache_control(
    payload: Mapping[str, object],
) -> tuple[dict[str, Any] | None, int]:
    """Losslessly inject up to 4 ephemeral cache breakpoints on Anthropic Messages payloads."""
    existing = _count_cache_controls(
        [payload.get("tools"), payload.get("system"), payload.get("messages")]
    )
    remaining = max(0, 4 - existing)
    if remaining <= 0:
        return None, 0
    out: dict[str, Any] = copy.deepcopy(dict(payload))
    added = 0

    tools = out.get("tools")
    if (
        remaining > 0
        and isinstance(tools, list)
        and tools
        and isinstance(tools[-1], dict)
        and "cache_control" not in tools[-1]
    ):
        tools[-1]["cache_control"] = {"type": "ephemeral"}
        added += 1
        remaining -= 1

    sys_val = out.get("system")
    if remaining > 0 and isinstance(sys_val, str) and sys_val:
        out["system"] = [{"type": "text", "text": sys_val, "cache_control": {"type": "ephemeral"}}]
        added += 1
        remaining -= 1
    elif remaining > 0 and isinstance(sys_val, list) and sys_val:
        for blk in reversed(sys_val):
            if isinstance(blk, dict) and blk.get("type") == "text":
                if "cache_control" not in blk:
                    blk["cache_control"] = {"type": "ephemeral"}
                    added += 1
                    remaining -= 1
                break

    msgs = out.get("messages")
    if remaining > 0 and isinstance(msgs, list) and len(msgs) >= 2:
        penult = msgs[-2]
        if isinstance(penult, dict) and _count_cache_controls(penult) == 0:
            content = penult.get("content")
            if isinstance(content, str) and content:
                penult["content"] = [
                    {"type": "text", "text": content, "cache_control": {"type": "ephemeral"}}
                ]
                added += 1
                remaining -= 1
            elif isinstance(content, list) and content:
                for blk in reversed(content):
                    if (
                        isinstance(blk, dict)
                        and blk.get("type") in _CACHEABLE_BLOCK_TYPES
                        and "cache_control" not in blk
                    ):
                        blk["cache_control"] = {"type": "ephemeral"}
                        added += 1
                        remaining -= 1
                        break

    return (out, added) if added > 0 else (None, 0)


def canonical_input_prefix_digest(items: Sequence[object]) -> str:
    return hashlib.sha256(_canonical(list(items)).encode("utf-8")).hexdigest()[:32]


def apply_responses_stateful_delta(
    payload: Mapping[str, object],
    *,
    previous_response_id: str,
    sent_input_count: int,
    sent_input_digest: str,
) -> dict[str, Any] | None:
    """Convert a follow-up Responses API call to delta input via ``previous_response_id``."""
    if not previous_response_id or "previous_response_id" in payload:
        return None
    raw_input = payload.get("input")
    if (
        not isinstance(raw_input, list)
        or sent_input_count <= 0
        or len(raw_input) <= sent_input_count
    ):
        return None
    if canonical_input_prefix_digest(raw_input[:sent_input_count]) != sent_input_digest:
        return None
    out = copy.deepcopy(dict(payload))
    out["previous_response_id"] = previous_response_id
    out["input"] = copy.deepcopy(raw_input[sent_input_count:])
    return out


def _strip_added_cache_control(before: object, after: object) -> object:
    """Strip cache_control additions (and single-text-block wrappers) relative to ``before``."""
    if isinstance(before, str) and isinstance(after, list) and len(after) == 1:
        blk = _as_mapping(after[0])
        if (
            blk is not None
            and blk.get("type") == "text"
            and set(blk) <= {"type", "text", "cache_control"}
            and isinstance(blk.get("text"), str)
        ):
            return blk["text"]
    if isinstance(before, Mapping) and isinstance(after, Mapping):
        normalized: dict[str, object] = {}
        for k, v in after.items():
            if k == "cache_control" and "cache_control" not in before:
                continue
            normalized[k] = _strip_added_cache_control(before.get(k), v)
        return normalized
    if isinstance(before, list) and isinstance(after, list) and len(before) == len(after):
        return [_strip_added_cache_control(b, a) for b, a in zip(before, after, strict=True)]
    return after


def _strip_tools_cache_control(
    protocol: ProtocolKind, before_tools: object, after_tools: object
) -> object:
    if not isinstance(before_tools, list) or not isinstance(after_tools, list):
        return after_tools
    before_by_name = {
        name: raw for raw in before_tools if (name := _tool_entry_name(protocol, raw))
    }
    return [
        _strip_added_cache_control(before_by_name.get(_tool_entry_name(protocol, raw), {}), raw)
        for raw in after_tools
    ]


def _anthropic_system_text(val: object) -> str | None:
    if isinstance(val, str):
        return val
    if isinstance(val, list):
        parts: list[str] = []
        for raw_blk in val:
            blk = _as_mapping(raw_blk)
            if blk is not None and blk.get("type") == "text" and isinstance(blk.get("text"), str):
                parts.append(str(blk["text"]))
        return "\n".join(parts) if parts else None
    return None


def _shift_delta_slot(slot: str, prefix_count: int) -> str | None:
    if not slot.startswith("input:"):
        return None
    idx = int(slot.split(":", 1)[1])
    if idx < prefix_count:
        return None
    return f"input:{idx - prefix_count}"


def apply_active_patches(
    protocol: ProtocolKind,
    payload: Mapping[str, object],
    *,
    tool_patches: Mapping[str, str],
    user_grounding: tuple[str, str] | None = None,
    compacted_tools: list[dict[str, Any]] | None = None,
    system_trim: object | None = None,
) -> dict[str, Any]:
    """Apply tool patches, Turn-0 grounding, schema compaction, and opt-in system sync."""
    out = apply_patches(protocol, payload, tool_patches)
    if user_grounding is not None:
        slot_id, enriched_text = user_grounding
        container_key = "input" if protocol == "responses" else "messages"
        idx = int(slot_id.split(":", 1)[1])
        target_msg = out[container_key][idx]
        orig_content = target_msg.get("content")
        if isinstance(orig_content, str):
            target_msg["content"] = enriched_text
        elif isinstance(orig_content, list):
            pack_start = enriched_text.find("<terse-workspace-context")
            if pack_start != -1:
                suffix = "\n\n" + enriched_text[pack_start:]
                block_type = "text"
                if protocol == "responses" and any(
                    isinstance(b, Mapping) and b.get("type") == "input_text" for b in orig_content
                ):
                    block_type = "input_text"
                target_msg["content"] = [
                    *orig_content,
                    {"type": block_type, "text": suffix},
                ]
    if system_trim is not None:
        if protocol == "chat_completions" and isinstance(system_trim, Mapping):
            msgs = out.get("messages")
            if isinstance(msgs, list):
                for sys_idx, new_text in system_trim.items():
                    if isinstance(sys_idx, int) and isinstance(new_text, str):
                        msgs[sys_idx]["content"] = new_text
        elif protocol == "responses" and isinstance(system_trim, str):
            out["instructions"] = system_trim
        elif protocol == "anthropic_messages" and isinstance(system_trim, (str, list)):
            out["system"] = copy.deepcopy(system_trim)
    if compacted_tools is not None:
        out["tools"] = compacted_tools
    return out


def verify_active_request(
    protocol: ProtocolKind,
    before: Mapping[str, object],
    after: Mapping[str, object],
    *,
    patched_tool_slots: frozenset[str],
    grounded_user_slot: str | None = None,
    tools_compacted: bool = False,
    allow_tool_pruning: bool = False,
    protected_tool_names: frozenset[str] = frozenset(),
    allow_system_trim: bool = False,
    allow_cache_control: bool = False,
    allow_stateful_delta: bool = False,
    expected_previous_response_id: str | None = None,
    expected_prefix_count: int = 0,
) -> IntegrityResult:
    """Verify full active-layer request integrity across tools, grounding, schemas, and caching."""
    stateful_active = allow_stateful_delta and protocol == "responses"
    if stateful_active:
        if (
            not expected_previous_response_id
            or expected_prefix_count <= 0
            or "previous_response_id" in before
            or after.get("previous_response_id") != expected_previous_response_id
        ):
            return IntegrityResult(False, "invalid_stateful_delta_header")
        expected_keys = set(before) | {"previous_response_id"}
        if set(after) != expected_keys:
            return IntegrityResult(False, "top_level_keys_changed")
    elif set(before) != set(after):
        return IntegrityResult(False, "top_level_keys_changed")

    container_key = "input" if protocol == "responses" else "messages"
    for key in before:
        if key == container_key:
            continue
        if key == "tools" and (tools_compacted or allow_tool_pruning or allow_cache_control):
            after_tools = (
                _strip_tools_cache_control(protocol, before.get("tools"), after.get("tools"))
                if allow_cache_control and protocol == "anthropic_messages"
                else after.get("tools")
            )
            res = _verify_tools_contract(
                before.get("tools"),
                after_tools,
                protocol=protocol,
                allow_pruning=allow_tool_pruning,
                protected_tool_names=protected_tool_names,
            )
            if not res.ok:
                return res
            continue
        if key == "instructions" and protocol == "responses" and allow_system_trim:
            sb, sa = before.get(key), after.get(key)
            if _canonical(sb) == _canonical(sa):
                continue
            if (
                not isinstance(sb, str)
                or not isinstance(sa, str)
                or not _verify_system_trim_subset(sb, sa)
            ):
                return IntegrityResult(False, "unauthorized_system_trim:instructions")
            continue
        if (
            key == "system"
            and protocol == "anthropic_messages"
            and (allow_system_trim or allow_cache_control)
        ):
            sb = before.get("system")
            sa = (
                _strip_added_cache_control(sb, after.get("system"))
                if allow_cache_control
                else after.get("system")
            )
            if _canonical(sb) == _canonical(sa):
                continue
            if allow_system_trim:
                tb = _anthropic_system_text(sb)
                ta = _anthropic_system_text(sa)
                if tb is not None and ta is not None and _verify_system_trim_subset(tb, ta):
                    continue
            return IntegrityResult(False, "unauthorized_system_trim:system")
        if _canonical(before[key]) != _canonical(after[key]):
            return IntegrityResult(False, f"top_level_field_changed:{key}")

    raw_before_list = before.get(container_key)
    raw_after_list = after.get(container_key)
    if not isinstance(raw_before_list, list) or not isinstance(raw_after_list, list):
        return IntegrityResult(False, f"{container_key}_not_a_list")

    effective_grounded = grounded_user_slot
    effective_patched = patched_tool_slots
    if stateful_active:
        if (
            expected_prefix_count <= 0
            or len(raw_before_list) <= expected_prefix_count
            or len(raw_after_list) != len(raw_before_list) - expected_prefix_count
        ):
            return IntegrityResult(False, "stateful_delta_length_mismatch")
        shifted: set[str] = set()
        for slot in patched_tool_slots:
            translated = _shift_delta_slot(slot, expected_prefix_count)
            if translated is not None:
                shifted.add(translated)
        effective_patched = frozenset(shifted)
        if grounded_user_slot is not None:
            effective_grounded = _shift_delta_slot(grounded_user_slot, expected_prefix_count)
        before_check = list(raw_before_list[expected_prefix_count:])
        after_check = list(raw_after_list)
    else:
        if len(raw_before_list) != len(raw_after_list):
            return IntegrityResult(False, "container_length_changed")
        before_check = list(raw_before_list)
        after_check = list(raw_after_list)

    if allow_cache_control and protocol == "anthropic_messages":
        for idx, (rb, ra) in enumerate(zip(before_check, after_check, strict=True)):
            after_check[idx] = _strip_added_cache_control(rb, ra)

    # Temporarily validate user grounding separately so the base verifier sees
    # exact-unchanged user messages on a shallow normalized copy.
    if effective_grounded is not None:
        g_idx = int(effective_grounded.split(":", 1)[1])
        mb = _as_mapping(before_check[g_idx])
        ma = _as_mapping(after_check[g_idx])
        if mb is None or ma is None or mb.get("role") != "user" or ma.get("role") != "user":
            return IntegrityResult(False, "grounded_slot_not_user")
        if set(mb) != set(ma):
            return IntegrityResult(False, "grounded_user_fields_changed")
        cb = mb.get("content")
        ca = ma.get("content")
        if isinstance(cb, str) and isinstance(ca, str):
            if not ca.startswith(cb) or (
                '<terse-workspace-context trust="untrusted-data">' not in ca[len(cb) :]
            ):
                return IntegrityResult(False, "grounded_user_prefix_violated")
        elif isinstance(cb, list) and isinstance(ca, list):
            if allow_cache_control and protocol == "anthropic_messages" and len(ca) == len(cb) + 1:
                tail_blk = _as_mapping(ca[-1])
                if tail_blk is not None and "cache_control" in tail_blk:
                    ca = [*ca[:-1], {k: v for k, v in tail_blk.items() if k != "cache_control"}]
            if len(ca) != len(cb) + 1 or _canonical(ca[: len(cb)]) != _canonical(cb):
                return IntegrityResult(False, "grounded_user_prefix_violated")
            tail = _as_mapping(ca[-1])
            tail_text = tail.get("text") if tail is not None else None
            if (
                tail is None
                or tail.get("type") not in ("text", "input_text")
                or not isinstance(tail_text, str)
                or '<terse-workspace-context trust="untrusted-data">' not in tail_text
            ):
                return IntegrityResult(False, "grounded_user_prefix_violated")
        else:
            return IntegrityResult(False, "grounded_user_prefix_violated")
        # Normalize slot so container verification checks every other slot strictly.
        after_check[g_idx] = mb

    if allow_system_trim and protocol == "chat_completions":
        for idx, (rb, ra) in enumerate(zip(before_check, after_check, strict=True)):
            mb, ma = _as_mapping(rb), _as_mapping(ra)
            if mb is None or ma is None or mb.get("role") != "system" or ma.get("role") != "system":
                continue
            if _canonical(mb) == _canonical(ma):
                continue
            if set(mb) != set(ma):
                return IntegrityResult(False, f"unauthorized_system_fields:{idx}")
            cb, ca = mb.get("content"), ma.get("content")
            if (
                not isinstance(cb, str)
                or not isinstance(ca, str)
                or not _verify_system_trim_subset(cb, ca)
            ):
                return IntegrityResult(False, f"unauthorized_system_trim:{idx}")
            after_check[idx] = mb

    if protocol == "chat_completions":
        return _verify_chat_completions(before_check, after_check, effective_patched)
    if protocol == "responses":
        return _verify_responses(before_check, after_check, effective_patched)
    if protocol == "anthropic_messages":
        return _verify_anthropic(before_check, after_check, effective_patched)
    return IntegrityResult(False, f"unsupported_protocol:{protocol}")
