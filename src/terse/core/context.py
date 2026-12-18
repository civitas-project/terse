"""Context engine core: fidelity, selection admission, rendering.

Pure synchronous functions over typed values. Deterministic ranking and
rendering: same inputs always produce byte-identical output, with no clocks,
randomness, or timestamps in the rendered surface (cache-aware stability).
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from dataclasses import dataclass, field
from enum import StrEnum

from terse.core.information import SourceSpan

ESTIMATE_KIND = "estimated:bytes/4"


class Fidelity(StrEnum):
    L0 = "L0"
    L1 = "L1"
    L2 = "L2"
    L3 = "L3"
    L4 = "L4"
    AUTO = "auto"


class Sufficiency(StrEnum):
    SUFFICIENT = "sufficient_for_declared_scope"
    PARTIAL = "partial"
    UNKNOWN = "unknown"
    BLOCKED = "blocked"


@dataclass(frozen=True)
class ContextRequest:
    query: str = ""
    anchors: tuple[str, ...] = ()
    fidelity: Fidelity = Fidelity.AUTO
    budget_tokens: int | None = None
    high_risk: bool = False
    expand_hops: int = 2
    max_candidates: int = 64
    purpose: str = ""

    def __post_init__(self) -> None:
        if self.budget_tokens is not None and self.budget_tokens < 0:
            raise ValueError("budget_tokens must be >= 0")
        if self.expand_hops < 0:
            raise ValueError("expand_hops must be >= 0")
        if self.max_candidates < 1:
            raise ValueError("max_candidates must be >= 1")


@dataclass(frozen=True)
class Candidate:
    ref_id: str
    relpath: str
    qualified_name: str
    match_kind: str  # anchor | symbol | dependency | lexical
    lexical_count: int = 0
    symbol_id: str | None = None
    # Established required evidence (e.g. a direct dependency of an anchor):
    # admission may not silently drop it.
    mandatory: bool = False


_MATCH_WEIGHTS = {"anchor": 100, "symbol": 80, "dependency": 40, "lexical": 10}
_GROUNDING_DIGITS_RE = re.compile(r"\d+")


def rank_candidates(candidates: list[Candidate] | tuple[Candidate, ...]) -> list[Candidate]:
    """Best first; exact anchors beat names beat lexical. Stable tie-breaks."""

    def key(c: Candidate) -> tuple[object, ...]:
        score = _MATCH_WEIGHTS.get(c.match_kind, 0) + min(c.lexical_count, 50)
        return (-score, c.relpath, c.qualified_name, c.ref_id, c.symbol_id or "")

    return sorted(candidates, key=key)


def deprioritize_excess_siblings(
    candidates: Sequence[Candidate], *, keep_per_family: int = 4
) -> list[Candidate]:
    """Keep up to `keep_per_family` members of large sibling families before unique items."""
    if keep_per_family < 1:
        return list(candidates)

    def family_key(c: Candidate) -> tuple[str, str, str] | None:
        if c.symbol_id is None or c.mandatory or c.match_kind == "anchor":
            return None
        short = c.qualified_name.rsplit(".", 1)[-1]
        if not _GROUNDING_DIGITS_RE.search(short):
            return None
        fam = _GROUNDING_DIGITS_RE.sub("#", short)
        return (c.relpath, c.match_kind, fam) if len(fam) >= 3 else None

    fam_counts: dict[tuple[str, str, str], int] = {}
    keys: list[tuple[str, str, str] | None] = []
    for c in candidates:
        k = family_key(c)
        keys.append(k)
        if k is not None:
            fam_counts[k] = fam_counts.get(k, 0) + 1

    seen: dict[tuple[str, str, str], int] = {}
    primary: list[Candidate] = []
    overflow: list[Candidate] = []
    for c, k in zip(candidates, keys, strict=True):
        if k is not None and fam_counts[k] >= 4:
            cnt = seen.get(k, 0) + 1
            seen[k] = cnt
            if cnt <= keep_per_family:
                primary.append(c)
            else:
                overflow.append(c)
        else:
            primary.append(c)
    return [*primary, *overflow]


def resolve_fidelity(requested: Fidelity, *, high_risk: bool) -> Fidelity:
    """AUTO resolves to L3; high-risk work is never served below L3."""
    if requested is Fidelity.AUTO:
        return Fidelity.L3
    if high_risk and requested in (Fidelity.L0, Fidelity.L1, Fidelity.L2):
        return Fidelity.L3
    return requested


def estimate_tokens(text: str) -> int:
    """Calibrated-by-default estimate; provenance is always 'estimated'."""
    size = len(text.encode("utf-8"))
    return (size + 3) // 4


@dataclass(frozen=True)
class BudgetedItem:
    item_id: str
    cost: int
    mandatory: bool = False


@dataclass(frozen=True)
class OmittedItem:
    item_id: str
    reason: str


def admit_items(
    items: list[BudgetedItem] | tuple[BudgetedItem, ...],
    *,
    budget_tokens: int | None,
    overhead: int = 0,
) -> tuple[list[BudgetedItem], list[OmittedItem]]:
    """Atomic admission: an item is admitted whole or omitted with a reason.

    Mandatory items are considered first; admission never truncates an item.
    `overhead` reserves the fixed cost of mandatory metadata (headers,
    omitted/unknown lines) that is always emitted with the bundle (B03):
    items are admitted only within `budget_tokens - overhead`.
    """
    if budget_tokens is None:
        return list(items), []
    if overhead < 0:
        raise ValueError("overhead must be >= 0")
    remaining = budget_tokens - overhead
    admitted_ids: set[str] = set()
    ordered = [i for i in items if i.mandatory] + [i for i in items if not i.mandatory]
    for item in ordered:
        if item.cost <= remaining:
            admitted_ids.add(item.item_id)
            remaining -= item.cost
    admitted = [i for i in items if i.item_id in admitted_ids]
    omitted = [
        OmittedItem(item_id=i.item_id, reason="budget")
        for i in items
        if i.item_id not in admitted_ids
    ]
    return admitted, omitted


def sufficiency_for(
    *,
    anchors_resolved: bool,
    mandatory_omitted: bool,
    any_items: bool,
    complete: bool = True,
) -> Sufficiency:
    """SUFFICIENT requires every required evidence class established (B02).

    `complete=False` marks known-incomplete coverage (ambiguous anchors,
    unresolved mandatory dependencies, incomplete discovery, truncated
    expansion, unavailable sources, or query-only retrieval without
    established semantic coverage): never sufficient.
    """
    if not any_items:
        return Sufficiency.BLOCKED if anchors_resolved else Sufficiency.UNKNOWN
    if mandatory_omitted or not anchors_resolved or not complete:
        return Sufficiency.PARTIAL
    return Sufficiency.SUFFICIENT


def merge_spans(spans: list[SourceSpan] | tuple[SourceSpan, ...]) -> list[SourceSpan]:
    """Merge overlapping/adjacent spans per (ref, version); deterministic."""
    groups: dict[tuple[str, str], list[SourceSpan]] = {}
    for span in spans:
        groups.setdefault((span.ref_id, span.version_digest), []).append(span)
    merged: list[SourceSpan] = []
    for (ref_id, version), group in sorted(groups.items()):
        ordered = sorted(group, key=lambda s: (s.start, s.end))
        start, end = ordered[0].start, ordered[0].end
        line_start, line_end = ordered[0].line_start, ordered[0].line_end
        for span in ordered[1:]:
            if span.start <= end:  # overlap or adjacency (end is exclusive)
                end = max(end, span.end)
                line_start = min(line_start, span.line_start)
                line_end = max(line_end, span.line_end)
            else:
                merged.append(SourceSpan(ref_id, version, start, end, line_start, line_end))
                start, end = span.start, span.end
                line_start, line_end = span.line_start, span.line_end
        merged.append(SourceSpan(ref_id, version, start, end, line_start, line_end))
    return merged


@dataclass(frozen=True)
class BundleItem:
    ref_id: str
    relpath: str
    version_digest: str
    fidelity: Fidelity
    body: str
    span: SourceSpan | None = None
    encoding: str = "utf-8"
    provenance: str = "workspace"

    def header_line(self) -> str:
        """Exact per-item header line emitted by `render_text` (A03)."""
        span_desc = (
            f"lines={self.span.line_start}-{self.span.line_end} "
            f"bytes={self.span.start}-{self.span.end}"
            if self.span
            else "span=whole"
        )
        return (
            f"--- {self.relpath} ref={self.ref_id} version={self.version_digest[:12]} "
            f"fidelity={self.fidelity.value} {span_desc} "
            f"encoding={self.encoding} provenance={self.provenance} ---"
        )

    @property
    def cost_estimate(self) -> int:
        # Complete emitted block: header line + body + separators (A03).
        return estimate_tokens(self.header_line() + "\n" + self.body) + 2


@dataclass(frozen=True)
class OmittedRef:
    ref_id: str
    relpath: str
    reason: str


@dataclass(frozen=True)
class ContextBundle:
    workspace_id: str
    generation: int
    sufficiency: Sufficiency
    items: tuple[BundleItem, ...] = ()
    omitted: tuple[OmittedRef, ...] = ()
    unknown: tuple[str, ...] = ()
    budget_tokens: int | None = None
    used_estimate_tokens: int = 0
    estimate_kind: str = ESTIMATE_KIND
    extra: dict[str, object] = field(default_factory=dict)

    def to_dict(self) -> dict[str, object]:
        return {
            "workspace_id": self.workspace_id,
            "generation": self.generation,
            "sufficiency": self.sufficiency.value,
            "budget_tokens": self.budget_tokens,
            "used_estimate_tokens": self.used_estimate_tokens,
            "estimate_kind": self.estimate_kind,
            "items": [
                {
                    "ref": item.ref_id,
                    "relpath": item.relpath,
                    "version": item.version_digest,
                    "fidelity": item.fidelity.value,
                    "encoding": item.encoding,
                    "provenance": item.provenance,
                    "span": (
                        {
                            "start": item.span.start,
                            "end": item.span.end,
                            "line_start": item.span.line_start,
                            "line_end": item.span.line_end,
                        }
                        if item.span
                        else None
                    ),
                    "body": item.body,
                }
                for item in self.items
            ],
            "omitted": [
                {"ref": o.ref_id, "relpath": o.relpath, "reason": o.reason} for o in self.omitted
            ],
            "unknown": list(self.unknown),
        }


def render_text(bundle: ContextBundle, *, adaptive: bool = False) -> str:
    """Deterministic text rendering; stable prefix, sorted items.

    ``adaptive`` only changes the representation of homogeneous typed rows
    (omitted references, file metadata); the legacy text remains the default
    and the fallback whenever a table cannot round-trip or the complete
    adaptive rendering does not save tokens.
    """
    header = (
        f"terse-context v1 workspace={bundle.workspace_id} generation={bundle.generation} "
        f"sufficiency={bundle.sufficiency.value} budget={bundle.budget_tokens} "
        f"used_estimate={bundle.used_estimate_tokens} estimate={bundle.estimate_kind}"
    )
    ordered = sorted(
        bundle.items,
        key=lambda i: (i.relpath, i.span.start if i.span else 0, i.ref_id),
    )
    omitted_legacy = [
        f"omitted: ref={omitted.ref_id} relpath={omitted.relpath} reason={omitted.reason}"
        for omitted in bundle.omitted
    ]
    legacy_lines = [header]
    for item in ordered:
        legacy_lines.append(item.header_line())
        legacy_lines.append(item.body.rstrip("\n"))
    legacy_lines.extend(omitted_legacy)
    legacy_lines.extend(f"unknown: {unknown}" for unknown in bundle.unknown)
    legacy_text = "\n".join(legacy_lines) + "\n"
    if not adaptive:
        return legacy_text
    candidate = _adaptive_text(bundle, header, ordered, omitted_legacy)
    if estimate_tokens(candidate) >= estimate_tokens(legacy_text):
        return legacy_text
    return candidate


_ITEM_COLUMNS = (
    "ref",
    "relpath",
    "version",
    "fidelity",
    "line_start",
    "line_end",
    "byte_start",
    "byte_end",
    "encoding",
    "provenance",
)
_BODY_MARKER_PREFIX = "--- body "


def _item_metadata_row(item: BundleItem) -> tuple[object, ...]:
    span = item.span
    return (
        item.ref_id,
        item.relpath,
        item.version_digest[:12],
        item.fidelity.value,
        span.line_start if span else None,
        span.line_end if span else None,
        span.start if span else None,
        span.end if span else None,
        item.encoding,
        item.provenance,
    )


def _adaptive_text(
    bundle: ContextBundle,
    header: str,
    ordered: Sequence[BundleItem],
    omitted_legacy: Sequence[str],
) -> str:
    from terse.core.rendering import render_table

    lines = [header]
    item_decision = None
    if ordered:
        item_decision = render_table(
            list(_ITEM_COLUMNS),
            [_item_metadata_row(item) for item in ordered],
            legacy_text="\n".join(item.header_line() for item in ordered),
            overhead_text=f"items ({','.join(_ITEM_COLUMNS)}):\n",
        )
    if item_decision is not None and item_decision.mode == "adaptive":
        lines.append(f"items ({','.join(_ITEM_COLUMNS)}):")
        lines.append(item_decision.text)
        for index, item in enumerate(ordered, start=1):
            body = item.body.rstrip("\n")
            if any(line.startswith(_BODY_MARKER_PREFIX) for line in body.splitlines()):
                # The body/metadata association would be ambiguous.
                item_decision = None
                break
            # The row index is the explicit ID attaching this body to its row.
            lines.append(f"{_BODY_MARKER_PREFIX}{index} ---")
            lines.append(body)
    if item_decision is None or item_decision.mode != "adaptive":
        lines = [header]
        for item in ordered:
            lines.append(item.header_line())
            lines.append(item.body.rstrip("\n"))
    rendered_omitted = False
    if bundle.omitted:
        omitted_header = "omitted rows (ref,relpath,reason):"
        decision = render_table(
            ["ref", "relpath", "reason"],
            [(o.ref_id, o.relpath, o.reason) for o in bundle.omitted],
            legacy_text="\n".join(omitted_legacy),
            overhead_text=omitted_header + "\n",
        )
        if decision.mode == "adaptive":
            lines.append(omitted_header)
            lines.append(decision.text)
            rendered_omitted = True
    if not rendered_omitted:
        lines.extend(omitted_legacy)
    lines.extend(f"unknown: {unknown}" for unknown in bundle.unknown)
    return "\n".join(lines) + "\n"


_GROUNDING_IMPORTANT = ("TODO", "FIXME", "BUG", "HACK", "XXX")
_GROUNDING_DEF_RE = re.compile(
    r"^\s*(?:export\s+)?(?:async\s+)?(?:pub\s+(?:async\s+)?)?(?:def|class|function|fn|func)\s+([A-Za-z_]\w*)\b"
)


def _grounding_sibling_info(item: BundleItem) -> tuple[str, str] | None:
    """Return (first_symbol_name, digit_normalized_family) for foldable sibling items."""
    if item.span is None:
        return None
    upper = item.body.upper()
    if any(tok in upper for tok in _GROUNDING_IMPORTANT):
        return None
    for line in item.body.splitlines():
        if line.strip():
            m = _GROUNDING_DEF_RE.match(line)
            if not m:
                return None
            name = m.group(1)
            if not _GROUNDING_DIGITS_RE.search(name):
                return None
            family = _GROUNDING_DIGITS_RE.sub("#", name)
            return (name, family) if len(family) >= 3 else None
    return None


def _is_foldable_comment_or_blank(line: str) -> bool:
    stripped = line.strip()
    if not stripped:
        return True
    upper = stripped.upper()
    if any(tok in upper for tok in _GROUNDING_IMPORTANT):
        return False
    return stripped.startswith(("#", "//", "/*", "*"))


def render_grounding_text(bundle: ContextBundle, *, adaptive: bool = False) -> str:
    """Compact, line-numbered context rendering for Turn-0 active grounding.

    ``adaptive`` may table-ify the omitted-reference summary only when the
    legacy preview shows every path (no truncation): the same evidence stays
    visible and the legacy text wins whenever the complete assembly is not
    smaller.
    """
    lines: list[str] = []
    ordered = sorted(
        bundle.items,
        key=lambda i: (i.relpath, i.span.start if i.span else 0, i.ref_id),
    )
    sib_infos = [_grounding_sibling_info(item) for item in ordered]
    item_idx = 0
    while item_idx < len(ordered):
        info = sib_infos[item_idx]
        item = ordered[item_idx]
        if info is not None:
            j = item_idx + 1
            while (
                j < len(ordered)
                and ordered[j].relpath == item.relpath
                and sib_infos[j] is not None
                and sib_infos[j][1] == info[1]  # type: ignore[index]
            ):
                j += 1
            if j - item_idx >= 4:
                first_span = ordered[item_idx].span
                last_span = ordered[j - 1].span
                first_name = info[0]
                last_name = sib_infos[j - 1][0]  # type: ignore[index]
                l_start = first_span.line_start if first_span else 1
                l_end = last_span.line_end if last_span else l_start
                lines.append(
                    f"### {item.relpath} (L{l_start}-{l_end}): "
                    f"[{j - item_idx} similar items {first_name}..{last_name} omitted]"
                )
                item_idx = j
                continue
        hdr = (
            f"### {item.relpath} (L{item.span.line_start}-{item.span.line_end})"
            if item.span
            else f"### {item.relpath}"
        )
        lines.append(hdr)
        base_line = item.span.line_start if item.span else 1
        raw_lines = item.body.rstrip("\n").splitlines()
        idx = 0
        total = len(raw_lines)
        while idx < total:
            if _is_foldable_comment_or_blank(raw_lines[idx]):
                end_idx = idx
                while end_idx < total and _is_foldable_comment_or_blank(raw_lines[end_idx]):
                    end_idx += 1
                run_len = end_idx - idx
                if run_len >= 5:
                    a = base_line + idx
                    b = base_line + end_idx - 1
                    lines.append(f"... [L{a}-L{b}: {run_len} comment/blank lines omitted]")
                    idx = end_idx
                    continue
            lines.append(f"{base_line + idx}| {raw_lines[idx]}")
            idx += 1
        item_idx += 1
    by_reason: dict[str, list[str]] = {}
    for omitted in bundle.omitted:
        bucket = by_reason.setdefault(omitted.reason, [])
        if omitted.relpath not in bucket:
            bucket.append(omitted.relpath)
    omitted_legacy: list[str] = []
    for reason, paths in by_reason.items():
        preview = ", ".join(paths[:12])
        if len(paths) > 12:
            preview += f", ... (+{len(paths) - 12} more)"
        omitted_legacy.append(f"omitted ({reason}): {preview}")
    legacy_text = "\n".join([*lines, *omitted_legacy]) + "\n" if lines or omitted_legacy else ""
    if not adaptive:
        return legacy_text
    candidate_lines = list(lines)
    rendered_omitted = False
    if by_reason and all(len(paths) <= 12 for paths in by_reason.values()):
        from terse.core.rendering import render_table

        table_header = "omitted rows (reason,relpath):"
        decision = render_table(
            ["reason", "relpath"],
            [(reason, path) for reason, paths in by_reason.items() for path in paths],
            legacy_text="\n".join(omitted_legacy),
            overhead_text=table_header + "\n",
        )
        if decision.mode == "adaptive":
            candidate_lines.extend([table_header, decision.text])
            rendered_omitted = True
    if not rendered_omitted:
        candidate_lines.extend(omitted_legacy)
    candidate_text = "\n".join(candidate_lines) + "\n" if candidate_lines else ""
    if not candidate_text or estimate_tokens(candidate_text) >= estimate_tokens(legacy_text):
        return legacy_text
    return candidate_text
