"""Adaptive context rendering: typed rendering decisions in the pure core.

Transport selection and renderer selection are independent: this module
never chooses a wire protocol, it only decides how to represent a typed
value the model will see.

Rules:

- Table rows must come from a known producer and round-trip exactly through
  the deterministic CSV dialect; otherwise the candidate is rejected.
- Selected source, patches and tracebacks stay verbatim: no normalization,
  no reindentation, no line-ending changes. Provenance is added outside the
  span.
- Nested or heterogeneous structured data becomes compact JSON with exact
  values and preserved order.
- Unknown, sensitive, ambiguous or unsafe input keeps its existing safe
  representation.
- The legacy representation wins ties, invalid candidates and no-gain
  cases. Token counts are estimates, never claims.
"""

from __future__ import annotations

import json
import math
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from terse.core.measurement import estimate_tokens


def _estimate(text: str) -> int:
    """Bytes/4 estimate over UTF-8 text (an estimate, never a claim).

    ``surrogatepass`` keeps the estimate total for unpaired surrogates: such
    text is never emitted, but it still reaches the safe fallback path.
    """
    return estimate_tokens(len(text.encode("utf-8", "surrogatepass")))


MAX_TABLE_ROWS = 500
MAX_TABLE_CELLS = 5000
MAX_RENDER_BYTES = 256 * 1024
MAX_JSON_NESTING = 32


@dataclass(frozen=True)
class RenderDecision:
    """One rendering choice. ``mode == "legacy"`` always carries safe text."""

    mode: str  # "adaptive" | "legacy"
    kind: str  # "table" | "verbatim" | "json" | "passthrough"
    text: str
    reason: str
    estimated_tokens: int


def _legacy(text: str, reason: str) -> RenderDecision:
    return RenderDecision(
        mode="legacy",
        kind="passthrough",
        text=text,
        reason=reason,
        estimated_tokens=_estimate(text),
    )


def _bounded(text: str) -> bool:
    return len(text.encode("utf-8", "surrogatepass")) <= MAX_RENDER_BYTES


# -- Deterministic CSV tables -------------------------------------------------

_CSV_SPECIALS = (",", '"', "\n", "\r")


def _csv_field(value: object) -> str:
    if value is None:
        return ""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    text = str(value)
    if any(ch in text for ch in _CSV_SPECIALS) or text != text.strip():
        return '"' + text.replace('"', '""') + '"'
    return text


def _column_type(values: Sequence[object]) -> str | None:
    """Declared type for a column, or None when the values are heterogeneous."""
    present = [v for v in values if v is not None]
    nullable = len(present) != len(values)
    if not present:
        return "null"
    base: str
    if all(isinstance(v, bool) for v in present):
        base = "boolean"
    elif all(isinstance(v, int) and not isinstance(v, bool) for v in present):
        base = "integer"
    elif all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in present):
        base = "number"
    elif all(isinstance(v, str) for v in present):
        base = "string"
    else:
        return None
    return f"{base}|null" if nullable else base


_AMBIGUOUS_STRINGS = frozenset({"null", "none", "true", "false"})
_NUMBER_LIKE = re.compile(r"^[+-]?(?:\d+(?:\.\d*)?|\.\d+)(?:[eE][+-]?\d+)?$")


def _valid_table_cell(present_type: str, nullable: bool, value: object) -> bool:
    if value is None:
        return nullable or present_type == "null"
    if present_type == "string":
        if not isinstance(value, str):
            return False
        # Empty strings are indistinguishable from a missing value in CSV.
        if value == "":
            return False
        if any(ord(ch) < 0x20 and ch not in ("\n", "\t") for ch in value):
            return False
        # A literal sentinel-looking string in a nullable column would be
        # indistinguishable from the missing marker or another primitive.
        ambiguous = nullable and (
            value.lower() in _AMBIGUOUS_STRINGS or _NUMBER_LIKE.match(value) is not None
        )
        return not ambiguous
    if present_type == "boolean":
        return isinstance(value, bool)
    if present_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if present_type == "number":
        return isinstance(value, (int, float)) and not isinstance(value, bool)
    return False


def _csv_table(columns: Sequence[str], rows: Sequence[Sequence[object]]) -> tuple[str, str] | None:
    """Render a header-once CSV table, or None when it cannot round-trip."""
    if not columns or len(set(columns)) != len(columns):
        return None
    if any(
        (not isinstance(c, str)) or not c or any(ch in c for ch in _CSV_SPECIALS) for c in columns
    ):
        return None
    if not rows or any(len(row) != len(columns) for row in rows):
        return None
    types: list[str] = []
    for index in range(len(columns)):
        declared = _column_type([row[index] for row in rows])
        if declared is None:
            return None
        types.append(declared)
        base = declared.split("|", 1)[0]
        if not all(_valid_table_cell(base, declared.endswith("|null"), row[index]) for row in rows):
            return None
    header = ",".join(f"{name}:{kind}" for name, kind in zip(columns, types, strict=True))
    body = [",".join(_csv_field(value) for value in row) for row in rows]
    return "\n".join([header, *body]), header


def render_table(
    columns: Sequence[str],
    rows: Sequence[Sequence[object]],
    *,
    legacy_text: str,
    max_rows: int = MAX_TABLE_ROWS,
    max_cells: int = MAX_TABLE_CELLS,
    overhead_text: str = "",
) -> RenderDecision:
    """Header-once CSV for typed homogeneous rows from a known producer.

    ``overhead_text`` is fixed text the caller must emit alongside the table
    (for example a section header); it is charged to the candidate so a table
    that only wins before the overhead is correctly rejected as no-gain.
    """
    if len(rows) > max_rows or len(rows) * len(columns) > max_cells:
        return _legacy(legacy_text, "table_over_bounds")
    rendered = _csv_table(columns, rows)
    if rendered is None:
        return _legacy(legacy_text, "table_not_roundtrip_safe")
    text, _header = rendered
    if not _bounded(text):
        return _legacy(legacy_text, "table_over_bounds")
    tokens = _estimate(overhead_text + text)
    if tokens >= _estimate(legacy_text):
        return _legacy(legacy_text, "no_gain")
    return RenderDecision(
        mode="adaptive", kind="table", text=text, reason="typed_rows", estimated_tokens=tokens
    )


# -- Verbatim spans ------------------------------------------------------------


def render_verbatim(
    span: str,
    *,
    legacy_text: str,
    provenance: str = "",
    required: bool = False,
) -> RenderDecision:
    """Exact span preservation with provenance outside the span."""
    if not _bounded(span):
        return _legacy(legacy_text, "span_over_bounds")
    text = f"{provenance}\n{span}" if provenance else span
    tokens = _estimate(text)
    if not required and tokens >= _estimate(legacy_text):
        return _legacy(legacy_text, "no_gain")
    return RenderDecision(
        mode="adaptive", kind="verbatim", text=text, reason="verbatim_span", estimated_tokens=tokens
    )


# -- Structured data -----------------------------------------------------------


class _DuplicateKey(ValueError):
    pass


class _NonFinite(ValueError):
    pass


def _pairs_hook(pairs: list[tuple[str, object]]) -> dict[str, object]:
    seen: set[str] = set()
    for key, _value in pairs:
        if key in seen:
            raise _DuplicateKey(key)
        seen.add(key)
    return dict(pairs)


def _reject_constant(name: str) -> object:
    raise _NonFinite(name)


def _depth_ok(value: object, depth: int = 1) -> bool:
    if depth > MAX_JSON_NESTING:
        return False
    if isinstance(value, Mapping):
        return all(_depth_ok(item, depth + 1) for item in value.values())
    if isinstance(value, (list, tuple)):
        return all(_depth_ok(item, depth + 1) for item in value)
    return True


def parse_json_strict(text: str) -> object | None:
    """Parse JSON rejecting duplicate keys, non-finite numbers and deep nesting."""
    try:
        value = json.loads(text, object_pairs_hook=_pairs_hook, parse_constant=_reject_constant)
    except (json.JSONDecodeError, UnicodeDecodeError, _DuplicateKey, _NonFinite):
        return None
    if not _depth_ok(value):
        return None
    return value  # type: ignore[no-any-return]  # json.loads is typed Any


def render_structured(value: object, *, legacy_text: str) -> RenderDecision:
    """Compact JSON preserving types, order where meaningful, and exact values."""
    if not _depth_ok(value):
        return _legacy(legacy_text, "structured_over_bounds")
    try:
        text = json.dumps(value, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except (TypeError, ValueError):
        return _legacy(legacy_text, "structured_not_serializable")
    if not _bounded(text):
        return _legacy(legacy_text, "structured_over_bounds")
    tokens = _estimate(text)
    if tokens >= _estimate(legacy_text):
        return _legacy(legacy_text, "no_gain")
    return RenderDecision(
        mode="adaptive", kind="json", text=text, reason="compact_json", estimated_tokens=tokens
    )


def render_json_text(text: str) -> RenderDecision:
    """Adaptive candidate for a tool result that is itself strict JSON.

    Only JSON whitespace outside strings is removed: every other token keeps
    its exact spelling (numeric exponents, negative zero, escapes, Unicode and
    key order are never reserialized).
    """
    candidate = minify_json_text(text)
    if candidate is None:
        return _legacy(text, "not_structured")
    tokens = _estimate(candidate)
    if tokens >= _estimate(text):
        return _legacy(text, "no_gain")
    return RenderDecision(
        mode="adaptive",
        kind="json",
        text=candidate,
        reason="compact_json",
        estimated_tokens=tokens,
    )


# -- Exact JSON minification ---------------------------------------------------


class _JsonNumber:
    """A number literal retained as text for validation only; never converted."""

    __slots__ = ("literal",)

    def __init__(self, literal: str) -> None:
        self.literal = literal


def _json_number(literal: str) -> _JsonNumber:
    return _JsonNumber(literal)


def _unicode_ok(value: object) -> bool:
    """Every decoded string must be encodable UTF-8 (no unpaired surrogates)."""
    if isinstance(value, str):
        try:
            value.encode("utf-8", "strict")
        except UnicodeEncodeError:
            return False
        return True
    if isinstance(value, Mapping):
        return all(_unicode_ok(key) and _unicode_ok(item) for key, item in value.items())
    if isinstance(value, (list, tuple)):
        return all(_unicode_ok(item) for item in value)
    return True


def _nesting_within(text: str) -> bool:
    """Cheap linear depth bound before the recursive decoder sees the input."""
    depth = 0
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
        elif ch in "[{":
            depth += 1
            if depth > MAX_JSON_NESTING:
                return False
        elif ch in "]}":
            depth -= 1
    return True


def _parse_json_exact(text: str) -> object | None:
    """Validate strict JSON keeping number tokens as text (no float conversion)."""
    try:
        value = json.loads(
            text,
            object_pairs_hook=_pairs_hook,
            parse_constant=_reject_constant,
            parse_int=_json_number,
            parse_float=_json_number,
        )
    except (json.JSONDecodeError, UnicodeDecodeError, _DuplicateKey, _NonFinite):
        return None
    if not _depth_ok(value) or not _unicode_ok(value):
        return None
    return value  # type: ignore[no-any-return]  # json.loads is typed Any


_JSON_WHITESPACE = frozenset(" \t\n\r")


def minify_json_text(text: str) -> str | None:
    """Remove JSON whitespace outside strings, or None when unsafe.

    Validation runs before the scan: strict syntax, duplicate decoded keys,
    non-JSON constants, unpaired surrogates and excess nesting all fall back
    to the original text. The scan itself is bounded and linear with explicit
    string/escape state, so a candidate that is not smaller is discarded.
    """
    if not _bounded(text) or not _nesting_within(text):
        return None
    value = _parse_json_exact(text)
    if value is None or not isinstance(value, (Mapping, list)):
        return None
    out: list[str] = []
    in_string = False
    escaped = False
    for ch in text:
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
        elif ch == '"':
            in_string = True
            out.append(ch)
        elif ch in _JSON_WHITESPACE:
            continue
        else:
            out.append(ch)
    candidate = "".join(out)
    if len(candidate.encode("utf-8", "surrogatepass")) >= len(
        text.encode("utf-8", "surrogatepass")
    ):
        return None
    return candidate


# -- Logs and unknown input ----------------------------------------------------


def render_log(text: str) -> RenderDecision:
    """Test/compiler logs keep the existing filtered text."""
    return _legacy(text, "existing_filtered_text")


def render_unknown(text: str) -> RenderDecision:
    """Unknown, sensitive or ambiguous input keeps its safe representation."""
    return _legacy(text, "unknown_or_unsafe")


def choose_rendering(candidates: Sequence[RenderDecision], *, legacy_text: str) -> RenderDecision:
    """Cheapest valid adaptive candidate, else legacy (ties prefer legacy)."""
    legacy = _legacy(legacy_text, "legacy")
    valid = [
        c
        for c in candidates
        if c.mode == "adaptive" and c.text and math.isfinite(c.estimated_tokens)
    ]
    if not valid:
        return legacy
    best = min(valid, key=lambda c: c.estimated_tokens)
    if best.estimated_tokens >= legacy.estimated_tokens:
        return legacy
    return best
