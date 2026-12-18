"""Deterministic optimization core: filtering, folding, and grounding.

Evidence-preserving tool-output filters for known formats, conservative
admission/bypass, and bounded dependency traversal. Unknown, malformed,
sensitive, small, or unrecoverable input always passes through unchanged.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

MARKER = "terse-filtered:"
NEUTRAL_REF_PREFIX = "[exact original retained: ref=blob:"
BYPASS_MAX_BYTES = 1024

# The application layer appends this line to every transformed result; its
# estimated cost is reserved in the net-benefit check so a transformation
# never increases estimated tokens once the wrapper is included (A12).
RECOVERY_WRAPPER_TEMPLATE = (
    "\nOriginal authorized output: ref=blob:{digest}; retained version={digest}\n"
)
NEUTRAL_RECOVERY_TEMPLATE = "\n[exact original retained: ref=blob:{digest}]\n"


def recovery_wrapper_line(digest: str) -> str:
    return RECOVERY_WRAPPER_TEMPLATE.format(digest=digest)


def neutral_recovery_line(digest: str) -> str:
    return NEUTRAL_RECOVERY_TEMPLATE.format(digest=digest)


def is_already_transformed(content: str) -> bool:
    return content.startswith(MARKER) or NEUTRAL_REF_PREFIX in content


def _estimate_tokens(text: str) -> int:
    return (len(text.encode("utf-8")) + 3) // 4


RECOVERY_WRAPPER_TOKENS = _estimate_tokens(RECOVERY_WRAPPER_TEMPLATE.format(digest="0" * 64))

_COMMAND_PATTERNS = {
    "pytest": re.compile(r"\bpytest\b|\bpy\.test\b"),
    "cargo_test": re.compile(r"\bcargo\s+test\b"),
    "go_test": re.compile(r"\bgo\s+test\b"),
    "js_test": re.compile(
        r"\b(?:npm\s+test|pnpm\s+test|yarn\s+test|bun\s+test|"
        r"(?:npx\s+|pnpm\s+|bunx\s+)?(?:vitest|jest))\b"
    ),
    "compiler": re.compile(
        r"\b(gcc|g\+\+|cc|c\+\+|clang|clang\+\+|rustc|cargo|javac|tsc|dotnet)\b"
        r"|\bgo build\b|\bmvn\b|\bgradle\b"
    ),
    "git": re.compile(r"\bgit\s+(status|diff|log)\b"),
    "grep": re.compile(r"\b(rg|grep|egrep|fgrep|ripgrep)\b"),
}

_QUOTED_TERM = re.compile(r"(?:`([^`\n]{3,80})`|'([^'\n]{3,80})'|\"([^\"\n]{3,80})\")")
_IDENT_TERM = re.compile(
    r"\b(?:[A-Za-z0-9_.-]+/[A-Za-z0-9_./-]+|[A-Za-z_][A-Za-z0-9_]*::[A-Za-z0-9_:]+|"
    r"[A-Za-z_][A-Za-z0-9_]*_[A-Za-z0-9_]+|[A-Za-z_][A-Za-z0-9_]*\.[A-Za-z0-9_]+|"
    r"[A-Z][a-z]+[A-Z][A-Za-z0-9]*)\b"
)
_STOP_TERMS = frozenset(
    {
        "the",
        "and",
        "for",
        "with",
        "from",
        "that",
        "this",
        "only",
        "reply",
        "exact",
        "name",
        "file",
        "line",
        "test",
        "output",
        "true",
        "false",
        "none",
        "null",
    }
)
_GREP_LINE_NUM = re.compile(r"^([^\s:][^:\n]*):(\d+):(.*)$")
_GREP_LINE_PLAIN = re.compile(r"^([^\s:][^:\n]*):(.*)$")
_SIGNATURE_LINE = re.compile(
    r"^\s*(?:async\s+def|def|class|pub\s+(?:async\s+)?fn|fn|struct|enum|impl|"
    r"trait|interface|type|export\s+(?:async\s+)?function|export\s+class|function|func)\b"
)

_PYTEST_BANNER = re.compile(r"^={3,}.*(?:test session starts|\bin \d[\d.]*s\b).*={3,}$")
_FRAME_LINE = re.compile(r"^\s*File \"|^\S.*:\d+: in \S+")
_FAILURE_HEADER = re.compile(r"^_{2,} .* _{2,}$")

_SENSITIVE_PATTERNS = (
    re.compile(r"BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY"),
    re.compile(r"AKIA[0-9A-Z]{16}"),
    re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"),
    re.compile(r"xox[baprs]-[A-Za-z0-9-]{10,}"),
    re.compile(r"(?i)\b(?:password|passwd|api[_-]?key|secret|access[_-]?token)\b\s*[:=]\s*\S{4,}"),
    re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._-]{20,}"),
)


def _sensitive_maybe(text: str, lower: str) -> list[bool]:
    """Cheap necessary conditions before each regex scan.

    Each prefilter is implied by its pattern, so the verdict is unchanged;
    it only avoids running expensive case-insensitive scans over large,
    ordinary payloads.
    """
    return [
        "PRIVATE KEY" in text,
        "AKIA" in text,
        "_" in text and any(f"gh{kind}_" in text for kind in "pousr"),
        "-" in text and any(f"xox{kind}-" in text for kind in "baprs"),
        any(word in lower for word in ("password", "passwd", "api", "secret", "access")),
        "bearer" in lower,
    ]


def looks_sensitive(text: str) -> bool:
    lower = text.lower()
    possible = _sensitive_maybe(text, lower)
    return any(
        pattern.search(text)
        for pattern, maybe in zip(_SENSITIVE_PATTERNS, possible, strict=True)
        if maybe
    )


_PYTEST_SUMMARY = re.compile(
    r"(\d+) (failed|passed|errors?|warnings?|skipped|xfailed|xpassed|deselected)"
)
_COMPILER_LINE = re.compile(
    r":\d+:\d+: (?:fatal )?error:|:?\d+:\d+: (?:fatal )?error:|:\d+:\d+: warning:"
)
_GIT_PORCELAIN = re.compile(r"^[ MARCDU?!]{2} ")
_GIT_LONG_MARKERS = (
    "On branch",
    "Changes to be committed",
    "Changes not staged for commit",
    "Untracked files",
)


def extract_query_terms(texts: Sequence[str], *, max_terms: int = 24) -> tuple[str, ...]:
    """Deterministically extract high-signal query terms from recent intent texts."""
    if max_terms <= 0:
        return ()
    seen: set[str] = set()
    terms: list[str] = []

    def add(raw: str) -> None:
        cleaned = raw.strip().strip(".,;:()[]{}").lower()
        if len(cleaned) < 3 or cleaned in _STOP_TERMS or cleaned.isdigit():
            return
        if " " in cleaned and len(cleaned) > 48:
            return
        if cleaned not in seen:
            seen.add(cleaned)
            terms.append(cleaned)

    for text in texts:
        if not text:
            continue
        for match in _QUOTED_TERM.finditer(text):
            literal = match.group(1) or match.group(2) or match.group(3) or ""
            add(literal)
            for sub in _IDENT_TERM.findall(literal):
                add(sub)
            if len(terms) >= max_terms:
                return tuple(terms[:max_terms])
        for match in _IDENT_TERM.finditer(text):
            add(match.group(0))
            if len(terms) >= max_terms:
                return tuple(terms[:max_terms])
    return tuple(terms[:max_terms])


def _query_extra_indices(
    lines: Sequence[str],
    query_terms: tuple[str, ...],
    *,
    already_kept: set[int],
    context: int = 1,
    cap: int = 40,
) -> set[int]:
    """Return extra line indices matching selective query_terms (±context), capped."""
    if not query_terms or cap <= 0:
        return set()
    # Skip non-selective terms (e.g. a filename repeated on every test line).
    max_hits = max(8, len(lines) // 4)
    lowered_lines = [line.lower() for line in lines]
    selective_terms = [
        term for term in query_terms if 0 < sum(1 for ln in lowered_lines if term in ln) <= max_hits
    ]
    if not selective_terms:
        return set()
    extra: set[int] = set()
    n = len(lines)
    for idx, lowered in enumerate(lowered_lines):
        if any(term in lowered for term in selective_terms):
            lo = max(0, idx - context)
            hi = min(n, idx + context + 1)
            for j in range(lo, hi):
                if j not in already_kept and j not in extra:
                    extra.add(j)
                    if len(extra) >= cap:
                        return extra
    return extra


def should_bypass(
    *, original_bytes: int, recoverable: bool, supported: bool, sensitive: bool
) -> bool:
    """Conservative admission: bypass when recovery, format support,
    or positive net benefit is unknown, or the original is already small."""
    if sensitive or not recoverable or not supported:
        return True
    return original_bytes <= BYPASS_MAX_BYTES


@dataclass(frozen=True)
class ExecutionEvidence:
    tool: str
    output: str
    exit_code: int | None = None
    signal: int | None = None
    status: str | None = None  # success | failure | unknown (derived if None)
    attempt_id: str = ""
    truncated: bool = False
    command: str = ""
    query_terms: tuple[str, ...] = ()
    neutral: bool = False

    def effective_status(self) -> str:
        if self.status:
            return self.status
        if self.exit_code is None:
            return "unknown"
        return "success" if self.exit_code == 0 else "failure"


@dataclass(frozen=True)
class FilterResult:
    action: str  # pass | transform
    output: str
    format: str = "unknown"
    omitted_lines: int = 0
    diagnostics: tuple[str, ...] = ()


def _header(evidence: ExecutionEvidence, fmt: str, omitted: int) -> str:
    return (
        f"{MARKER} tool={evidence.tool} format={fmt} exit={evidence.exit_code} "
        f"signal={evidence.signal} status={evidence.effective_status()} "
        f"truncated={evidence.truncated} omitted_lines={omitted}"
    )


def _pass(evidence: ExecutionEvidence, fmt: str, reason: str) -> FilterResult:
    return FilterResult(action="pass", output=evidence.output, format=fmt, diagnostics=(reason,))


def _pytest_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    # No command identity: require banner structure, or real FAILED summary
    # lines (path::test shape) that prose does not produce.
    has_banner = any(_PYTEST_BANNER.match(line.strip()) for line in lines)
    has_failed = any(
        (line.startswith("FAILED ") or line.startswith("ERROR ")) and "::" in line for line in lines
    )
    if strict and not (has_banner or has_failed):
        return None
    summary: re.Match[str] | None = None
    summary_line = ""
    for line in lines:
        if "passed" not in line and "failed" not in line and "error" not in line:
            continue
        found = _PYTEST_SUMMARY.findall(line)
        if found and ("passed" in line or "failed" in line or "error" in line):
            match = _PYTEST_SUMMARY.search(line)
            if match:
                summary, summary_line = match, line
    failed_lines = [line for line in lines if line.startswith("FAILED ")]
    if summary is None and not failed_lines:
        return None

    counts: dict[str, int] = {}
    for amount, label in _PYTEST_SUMMARY.findall(summary_line):
        counts[label.rstrip("s")] = int(amount)
    kept_by_idx: dict[int, str] = {}
    in_warnings = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if "warnings summary" in line:
            in_warnings = True
            continue
        if in_warnings:
            if line.startswith("===") or line.startswith("---"):
                in_warnings = False
            elif stripped:
                kept_by_idx[idx] = stripped
                continue
        if line.startswith("FAILED ") or line.startswith("ERROR "):
            kept_by_idx[idx] = line.strip()
        elif (
            stripped.startswith("E ")
            or "AssertionError" in line
            or ("assert " in stripped and ("==" in stripped or "!=" in stripped))
            or _FRAME_LINE.match(line)
            or stripped.startswith(">")
            or _FAILURE_HEADER.match(stripped)
        ):
            kept_by_idx[idx] = stripped
    if evidence.query_terms:
        extra = _query_extra_indices(
            lines, evidence.query_terms, already_kept=set(kept_by_idx), context=1, cap=40
        )
        for idx in extra:
            stripped = lines[idx].strip()
            if stripped:
                kept_by_idx[idx] = stripped
    kept = [kept_by_idx[idx] for idx in sorted(kept_by_idx)]
    total_lines = len(lines)
    omitted = max(0, total_lines - len(kept))
    if summary is None:
        # Never fabricate counts the output did not report.
        count_text = f"{len(failed_lines)} failed (from FAILED lines; summary absent)"
    else:
        parts = counts.get("failed", 0), counts.get("passed", 0)
        count_text = f"{parts[0]} failed, {parts[1]} passed"
        extra_counts = {k: v for k, v in counts.items() if k not in ("failed", "passed") and v}
        if extra_counts:
            count_text += ", " + ", ".join(f"{v} {k}" for k, v in sorted(extra_counts.items()))
    if evidence.neutral:
        summary_hdr = (
            f"pytest: {count_text} "
            f"({omitted} passing/verbose lines omitted; use terse recover if needed)"
            if omitted
            else f"pytest: {count_text}"
        )
        body = [summary_hdr]
    else:
        body = [_header(evidence, "pytest", omitted), f"pytest: {count_text}"]
    body.extend(kept)
    return FilterResult(
        action="transform", output="\n".join(body) + "\n", format="pytest", omitted_lines=omitted
    )


_CARGO_PASS_LINE = re.compile(r"^\s*test\s+\S.*\s+\.\.\.\s+(?:ok|ignored)\s*$")
_CARGO_RESULT_LINE = re.compile(r"^test result:\s+(ok|FAILED)\.")
_GO_NOISE_LINE = re.compile(r"^(?:=== (?:RUN|PAUSE|CONT)\b|\s*--- PASS:)")
_GO_SUMMARY_LINE = re.compile(r"^(?:ok|FAIL)\s+\S+|^PASS$|^FAIL$")
_JS_PASS_LINE = re.compile(r"^\s*(?:✓|√|\(pass\)|PASS\s+\S)")
_JS_FAIL_LINE = re.compile(r"^\s*(?:×|✕|✗|\(fail\)|FAIL\s+\S|FAIL\b)")
_JS_SUMMARY_LINE = re.compile(
    r"^\s*(?:Test Files|Test Suites:|Tests:|Snapshots:|Time:|Ran all test suites|"
    r"\d+\s+pass\b|\d+\s+fail\b)"
)


def _cargo_test_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    has_result = any(_CARGO_RESULT_LINE.match(ln.strip()) for ln in lines)
    pass_count = sum(1 for ln in lines if _CARGO_PASS_LINE.match(ln))
    if not has_result or pass_count < (5 if strict else 3):
        return None
    kept_by_idx: dict[int, str] = {}
    in_failures = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if line.startswith("failures:") or line.startswith("---- "):
            in_failures = True
        if _CARGO_RESULT_LINE.match(stripped):
            in_failures = False
            kept_by_idx[idx] = stripped
            continue
        if line.startswith("running ") or " ... FAILED" in line or in_failures:
            kept_by_idx[idx] = line.rstrip()
    if not kept_by_idx:
        return None
    if evidence.query_terms:
        for idx in _query_extra_indices(
            lines, evidence.query_terms, already_kept=set(kept_by_idx), context=1, cap=40
        ):
            if lines[idx].strip():
                kept_by_idx[idx] = lines[idx].rstrip()
    kept = [kept_by_idx[i] for i in sorted(kept_by_idx) if kept_by_idx[i].strip()]
    omitted = max(0, len(lines) - len(kept))
    if omitted < 3:
        return None
    hdr = (
        f"cargo test: {pass_count} passing omitted"
        if evidence.neutral
        else _header(evidence, "cargo_test", omitted)
    )
    return FilterResult(
        action="transform",
        output="\n".join([hdr, *kept]) + "\n",
        format="cargo_test",
        omitted_lines=omitted,
    )


def _go_test_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    has_summary = any(_GO_SUMMARY_LINE.match(ln.strip()) for ln in lines)
    noise_count = sum(1 for ln in lines if _GO_NOISE_LINE.match(ln))
    if noise_count < (5 if strict else 3) or (strict and not has_summary):
        return None
    kept_by_idx: dict[int, str] = {}
    in_failure = False
    pending_run_block: list[tuple[int, str]] = []
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if line.startswith("=== RUN"):
            in_failure = False
            pending_run_block = [(idx, line.rstrip())]
            continue
        if (
            stripped.startswith("--- PASS:")
            or line.startswith("=== PAUSE")
            or line.startswith("=== CONT")
        ):
            in_failure = False
            pending_run_block = []
            continue
        if stripped.startswith("--- FAIL:"):
            in_failure = True
            for b_idx, b_line in pending_run_block:
                kept_by_idx[b_idx] = b_line
            pending_run_block = []
            kept_by_idx[idx] = line.rstrip()
            continue
        if _GO_SUMMARY_LINE.match(stripped):
            in_failure = False
            pending_run_block = []
            kept_by_idx[idx] = stripped
            continue
        if in_failure or "panic:" in stripped or "FAIL\t" in line:
            if stripped:
                kept_by_idx[idx] = line.rstrip()
        elif pending_run_block and stripped:
            pending_run_block.append((idx, line.rstrip()))
    if not kept_by_idx:
        return None
    if evidence.query_terms:
        for idx in _query_extra_indices(
            lines, evidence.query_terms, already_kept=set(kept_by_idx), context=1, cap=40
        ):
            if lines[idx].strip():
                kept_by_idx[idx] = lines[idx].rstrip()
    kept = [kept_by_idx[i] for i in sorted(kept_by_idx) if kept_by_idx[i].strip()]
    omitted = max(0, len(lines) - len(kept))
    if omitted < 3:
        return None
    hdr = (
        f"go test: {omitted} verbose lines omitted"
        if evidence.neutral
        else _header(evidence, "go_test", omitted)
    )
    return FilterResult(
        action="transform",
        output="\n".join([hdr, *kept]) + "\n",
        format="go_test",
        omitted_lines=omitted,
    )


def _js_test_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    has_summary = any(_JS_SUMMARY_LINE.match(ln) for ln in lines)
    pass_count = sum(1 for ln in lines if _JS_PASS_LINE.match(ln))
    if pass_count < (6 if strict else 4) or (strict and not has_summary):
        return None
    kept_by_idx: dict[int, str] = {}
    in_fail = False
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if _JS_SUMMARY_LINE.match(line):
            in_fail = False
            kept_by_idx[idx] = stripped
            continue
        if _JS_FAIL_LINE.match(line) or "FAIL " in line or "Error:" in line:
            in_fail = True
            kept_by_idx[idx] = line.rstrip()
            continue
        if _JS_PASS_LINE.match(line):
            in_fail = False
            continue
        if in_fail and stripped:
            kept_by_idx[idx] = line.rstrip()
    if not kept_by_idx:
        return None
    if evidence.query_terms:
        for idx in _query_extra_indices(
            lines, evidence.query_terms, already_kept=set(kept_by_idx), context=1, cap=40
        ):
            if lines[idx].strip():
                kept_by_idx[idx] = lines[idx].rstrip()
    kept = [kept_by_idx[i] for i in sorted(kept_by_idx) if kept_by_idx[i].strip()]
    omitted = max(0, len(lines) - len(kept))
    if omitted < 3:
        return None
    hdr = (
        f"js test: {pass_count} passing omitted"
        if evidence.neutral
        else _header(evidence, "js_test", omitted)
    )
    return FilterResult(
        action="transform",
        output="\n".join([hdr, *kept]) + "\n",
        format="js_test",
        omitted_lines=omitted,
    )


def _compiler_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    diagnostics: list[str] = []
    diag_indices: set[int] = set()
    seen: dict[str, int] = {}
    for idx, line in enumerate(lines):
        is_note = line.strip().startswith("note:")
        if _COMPILER_LINE.search(line) or is_note:
            seen[line] = seen.get(line, 0) + 1
            if seen[line] == 1:
                diagnostics.append(line)
                diag_indices.add(idx)
    # Compile-note lines are diagnostic context: keep them (deduped above).
    diagnostics = [
        ln for ln in diagnostics if _COMPILER_LINE.search(ln) or ln.strip().startswith("note:")
    ]
    if not any(_COMPILER_LINE.search(ln) for ln in diagnostics):
        return None
    if strict:
        nonblank = [ln for ln in lines if ln.strip()]
        diag_count = sum(1 for ln in diagnostics if _COMPILER_LINE.search(ln))
        # Diagnostic-bearing lines include compiler notes; count them in the
        # raw output (dedup would collapse repeated notes). Scattered
        # lookalikes in prose stay a small minority.
        bearing = sum(
            1 for ln in lines if _COMPILER_LINE.search(ln) or ln.strip().startswith("note:")
        )
        if diag_count < 1 or bearing < 3 or (nonblank and bearing < 0.25 * len(nonblank)):
            return None
    extra_lines: list[str] = []
    if evidence.query_terms:
        extra_idxs = _query_extra_indices(
            lines, evidence.query_terms, already_kept=diag_indices, context=1, cap=40
        )
        extra_lines = [lines[i] for i in sorted(extra_idxs) if lines[i].strip()]
    omitted = max(0, len(lines) - len(diagnostics) - len(extra_lines))
    body = (
        [f"compiler: {len(diagnostics)} diagnostics ({omitted} lines omitted)"]
        if evidence.neutral
        else [_header(evidence, "compiler", omitted)]
    )
    body.extend(diagnostics)
    body.extend(extra_lines)
    repeated = {ln: n for ln, n in seen.items() if n > 1}
    for line, count in repeated.items():
        body.append(f"(repeated x{count}: {line})")
    return FilterResult(
        action="transform", output="\n".join(body) + "\n", format="compiler", omitted_lines=omitted
    )


def _git_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    porcelain = [line for line in lines if _GIT_PORCELAIN.match(line)]
    nonblank = [line for line in lines if line.strip()]
    if len(porcelain) >= 10 and len(porcelain) == len(nonblank):
        # Group by XY status: every filename survives, prefix repetition does not.
        groups: dict[str, list[str]] = {}
        order: list[str] = []
        for line in porcelain:
            code, path = line[:2], line[3:]
            if code not in groups:
                groups[code] = []
                order.append(code)
            groups[code].append(path)
        omitted = max(0, len(lines) - len(porcelain))
        body = (
            [f"git: {len(porcelain)} entries"]
            if evidence.neutral
            else [_header(evidence, "git", omitted), f"git: {len(porcelain)} entries"]
        )
        for code in order:
            files = groups[code]
            body.append(f"{code} x{len(files)}:")
            body.extend(f"  {path}" for path in files)
        return FilterResult(
            action="transform", output="\n".join(body) + "\n", format="git", omitted_lines=omitted
        )
    if lines and any(
        marker in lines[0] or marker in "\n".join(lines[:3]) for marker in _GIT_LONG_MARKERS
    ):
        kept_indices = {
            idx
            for idx, line in enumerate(lines)
            if line.strip() and not line.strip().startswith("(use ")
        }
        if evidence.query_terms:
            kept_indices |= _query_extra_indices(
                lines, evidence.query_terms, already_kept=kept_indices, context=1, cap=40
            )
        kept = [lines[idx] for idx in sorted(kept_indices) if lines[idx].strip()]
        if len(lines) > 20 and len(kept) < len(lines):
            omitted = len(lines) - len(kept)
            body = (
                [f"git: {len(kept)} lines ({omitted} omitted)"]
                if evidence.neutral
                else [_header(evidence, "git", omitted)]
            )
            body.extend(kept)
            return FilterResult(
                action="transform",
                output="\n".join(body) + "\n",
                format="git",
                omitted_lines=omitted,
            )
    return None


def _grep_filter(
    evidence: ExecutionEvidence, lines: list[str], *, strict: bool
) -> FilterResult | None:
    """Group grep/ripgrep matches by file while keeping query-term matches."""
    nonblank = [ln for ln in lines if ln.strip()]
    if len(nonblank) < 8:
        return None
    pattern = _GREP_LINE_NUM if strict else _GREP_LINE_PLAIN
    grouped: dict[str, list[tuple[str, str]]] = {}
    file_order: list[str] = []
    matched_lines = 0
    for line in nonblank:
        match = _GREP_LINE_NUM.match(line) or (None if strict else pattern.match(line))
        if match is None:
            continue
        matched_lines += 1
        path = match.group(1)
        if len(match.groups()) == 3:
            entry = (match.group(2), match.group(3))
        else:
            entry = ("", match.group(2))
        if path not in grouped:
            grouped[path] = []
            file_order.append(path)
        grouped[path].append(entry)
    if matched_lines < 8 or matched_lines < 0.6 * len(nonblank):
        return None

    kept_count = 0
    body: list[str] = []
    query_terms = evidence.query_terms
    for path in file_order:
        entries = grouped[path]
        selected: list[tuple[str, str]] = []
        selected_indices: set[int] = set()
        if query_terms:
            for idx, (lineno, text) in enumerate(entries):
                lowered = f"{path}:{text}".lower()
                if any(term in lowered for term in query_terms):
                    selected.append((lineno, text))
                    selected_indices.add(idx)
                    if len(selected) >= 10:
                        break
        non_query_kept = 0
        for idx, (lineno, text) in enumerate(entries):
            if idx in selected_indices:
                continue
            if non_query_kept >= 5:
                break
            selected.append((lineno, text))
            selected_indices.add(idx)
            non_query_kept += 1
        body.append(f"{path} ({len(entries)} matches):")
        for lineno, text in selected:
            prefix = f"  {lineno}: " if lineno else "  "
            body.append(f"{prefix}{text[:240]}")
            kept_count += 1
        more = len(entries) - len(selected)
        if more > 0:
            body.append(f"  (+{more} more matches in {path})")
    omitted = max(0, matched_lines - kept_count)
    if omitted == 0:
        return None
    summary = f"grep: {matched_lines} matches across {len(file_order)} files ({omitted} omitted)"
    lines_out = (
        [summary, *body]
        if evidence.neutral
        else [_header(evidence, "grep", omitted), summary, *body]
    )
    return FilterResult(
        action="transform",
        output="\n".join(lines_out) + "\n",
        format="grep",
        omitted_lines=omitted,
    )


def compact_read_result(
    content: str,
    *,
    path: str,
    reason: str,
    digest: str,
    query_terms: tuple[str, ...] = (),
    max_signatures: int = 40,
    neutral: bool = False,
) -> str:
    """Collapse a large or superseded file-read output into an L1/L2 recoverable stub."""
    raw_bytes = len(content.encode("utf-8"))
    lines = content.splitlines()
    signatures: list[str] = []
    sig_indices: set[int] = set()
    for idx, line in enumerate(lines, start=1):
        if _SIGNATURE_LINE.match(line):
            signatures.append(f"L{idx}: {line.strip()[:160]}")
            sig_indices.add(idx - 1)
            if len(signatures) >= max_signatures:
                break
    query_hits: list[str] = []
    if query_terms:
        for idx, line in enumerate(lines, start=1):
            if (idx - 1) in sig_indices:
                continue
            lowered = line.lower()
            if any(term in lowered for term in query_terms):
                query_hits.append(f"L{idx}: {line.strip()[:180]}")
                if len(query_hits) >= 25:
                    break
    omitted = max(0, len(lines) - len(signatures) - len(query_hits))
    if neutral:
        header = f"[file {path}: {len(lines)} lines, {raw_bytes} bytes ({reason})]"
        wrapper = neutral_recovery_line(digest)
    else:
        header = (
            f"{MARKER} tool=read format=read_stub path={path} reason={reason} "
            f"bytes={raw_bytes} lines={len(lines)} omitted_lines={omitted}"
        )
        wrapper = recovery_wrapper_line(digest)
    body = [header]
    if signatures:
        body.append("signatures:")
        body.extend(f"  {sig}" for sig in signatures)
    if query_hits:
        body.append("query_matches:")
        body.extend(f"  {hit}" for hit in query_hits)
    return "\n".join(body) + wrapper


def compact_aged_tool_result(
    content: str,
    *,
    tool_name: str,
    reason: str,
    digest: str,
    query_terms: tuple[str, ...] = (),
    neutral: bool = False,
) -> str:
    """Collapse an aged tool result into an L1 stub with exact blob recovery."""
    raw_bytes = len(content.encode("utf-8"))
    lines = content.splitlines()
    head: list[str] = []
    head_indices: set[int] = set()
    for idx, line in enumerate(lines):
        stripped = line.strip()
        if not stripped:
            continue
        head.append(f"L{idx + 1}: {stripped[:180]}")
        head_indices.add(idx)
        if len(head) >= 3:
            break
    query_hits: list[str] = []
    if query_terms:
        for idx, line in enumerate(lines):
            if idx in head_indices:
                continue
            lowered = line.lower()
            if any(term in lowered for term in query_terms):
                query_hits.append(f"L{idx + 1}: {line.strip()[:180]}")
                if len(query_hits) >= 15:
                    break
    omitted = max(0, len(lines) - len(head) - len(query_hits))
    if neutral:
        header = f"[{tool_name} summary: {len(lines)} lines, {raw_bytes} bytes ({reason})]"
        wrapper = neutral_recovery_line(digest)
    else:
        header = (
            f"{MARKER} tool={tool_name} format=aged_stub reason={reason} "
            f"bytes={raw_bytes} lines={len(lines)} omitted_lines={omitted}"
        )
        wrapper = recovery_wrapper_line(digest)
    body = [header]
    if head:
        body.append("preview:")
        body.extend(f"  {ln}" for ln in head)
    if query_hits:
        body.append("query_matches:")
        body.extend(f"  {hit}" for hit in query_hits)
    return "\n".join(body) + wrapper


_FOLD_IMPORTANT = ("TODO", "FIXME", "BUG", "HACK", "XXX")
_LINE_NUM_RE = re.compile(r"^(\d+)(\|\s?|: )(.*)$")
_FN_FAMILY_DIGITS_RE = re.compile(r"\d+")
_MULTI_LANG_DECL_RE = re.compile(
    r"^\s*(?:export\s+)?(?:default\s+)?(?:async\s+)?(?:pub\s+(?:async\s+)?)?"
    r"(?:function\*?|fn|func|const|let)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)


def _is_foldable_comment_blank(line: str, query_terms: tuple[str, ...]) -> bool:
    stripped = line.strip()
    if not stripped:
        return not any(t in line.lower() for t in query_terms)
    upper = stripped.upper()
    if any(tok in upper for tok in _FOLD_IMPORTANT):
        return False
    low = line.lower()
    if any(t in low for t in query_terms):
        return False
    return stripped.startswith(("#", "//", "/*", "*"))


def _split_opencode_read_envelope(lines: list[str]) -> tuple[list[str], list[str], list[str]]:
    head: list[str] = []
    tail: list[str] = []
    start = 0
    end = len(lines)
    while start < end:
        s = lines[start].strip()
        if (
            s in ("<file>", "<content>", "<type>file</type>")
            or (s.startswith("<path>") and s.endswith("</path>"))
            or s.startswith("Created At: ")
            or s.startswith("Completed At: ")
            or s.startswith("Showing lines ")
            or s.startswith("Partial read (lines ")
        ):
            head.append(lines[start])
            start += 1
        else:
            break
    while end > start and (
        lines[end - 1].strip() in ("</file>", "</content>")
        or lines[end - 1].strip().startswith("(End of file")
    ):
        tail.append(lines[end - 1])
        end -= 1
    tail.reverse()
    return head, lines[start:end], tail


def _unwrap_line_numbers(lines: list[str]) -> tuple[list[int], list[str], list[str]]:
    non_empty = [ln for ln in lines if ln.strip()]
    matched = sum(1 for ln in non_empty if _LINE_NUM_RE.match(ln))
    if non_empty and matched * 5 >= len(non_empty) * 4:
        nums: list[int] = []
        src: list[str] = []
        for idx, ln in enumerate(lines, start=1):
            m = _LINE_NUM_RE.match(ln)
            if m:
                nums.append(int(m.group(1)))
                src.append(m.group(3))
            else:
                nums.append(idx)
                src.append(ln)
        return nums, lines, src
    return list(range(1, len(lines) + 1)), lines, lines


def strip_read_wrapper(content: str) -> str:
    """Strip OpenCode `<file>` envelope and line-number prefixes for content comparison."""
    if not content:
        return ""
    raw_all = content.splitlines()
    _head, inner_lines, _tail = _split_opencode_read_envelope(raw_all)
    _nums, _raw, src_lines = _unwrap_line_numbers(inner_lines)
    return "\n".join(src_lines)


def _fn_family(name: str) -> str:
    if not _FN_FAMILY_DIGITS_RE.search(name):
        return ""
    stripped = _FN_FAMILY_DIGITS_RE.sub("#", name)
    return stripped if len(stripped) >= 3 else ""


def _find_python_ast_folds(
    src_lines: list[str],
    line_nums: list[int],
    protected: set[int],
) -> dict[int, tuple[int, str]]:
    try:
        tree = ast.parse("\n".join(src_lines))
    except SyntaxError:
        py_folds = _find_python_line_folds(src_lines, line_nums, protected)
        if py_folds:
            return py_folds
        return _find_multilang_folds(src_lines, line_nums, protected)
    total = len(src_lines)
    fn_entries: list[tuple[str, str, int, int, int, bool]] = []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            dec_line = min((d.lineno for d in node.decorator_list), default=node.lineno)
            start_idx = max(0, dec_line - 1)
            end_idx = min(total - 1, (node.end_lineno or node.lineno) - 1)
            body_start = min(end_idx + 1, node.body[0].lineno - 1) if node.body else end_idx + 1
            is_prot = any(i in protected for i in range(start_idx, end_idx + 1))
            fn_entries.append(
                (node.name, _fn_family(node.name), start_idx, end_idx, body_start, is_prot)
            )

    folds: dict[int, tuple[int, str]] = {}
    i = 0
    while i < len(fn_entries):
        _name, family, start_idx, end_idx, body_start, is_prot = fn_entries[i]
        if family and not is_prot:
            j = i + 1
            while (
                j < len(fn_entries)
                and fn_entries[j][1] == family
                and not fn_entries[j][5]
                and fn_entries[j][2] <= fn_entries[j - 1][3] + 4
            ):
                # Allow only blank/comment lines between family members
                gap_ok = all(
                    _is_foldable_comment_blank(src_lines[k], ())
                    for k in range(fn_entries[j - 1][3] + 1, fn_entries[j][2])
                )
                if not gap_ok:
                    break
                j += 1
            if j - i >= 4:
                g_start = fn_entries[i][2]
                g_end = fn_entries[j - 1][3]
                summary = (
                    f"... [L{line_nums[g_start]}-L{line_nums[g_end]}: "
                    f"{j - i} similar functions "
                    f"({fn_entries[i][0]}..{fn_entries[j - 1][0]}) omitted]"
                )
                folds[g_start] = (g_end, summary)
                i = j
                continue
        if not is_prot and (end_idx - start_idx + 1) > 12 and body_start <= end_idx:
            # Keep decorators and `def` signature lines; fold body only.
            b_len = end_idx - body_start + 1
            summary = (
                f"    ... [L{line_nums[body_start]}-L{line_nums[end_idx]}: {b_len} lines omitted]"
            )
            folds[body_start] = (end_idx, summary)
        i += 1
    return folds


_PY_LINE_DEF_RE = re.compile(r"^([ \t]*)(?:async\s+)?def\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(")


def _find_python_line_folds(
    src_lines: list[str],
    line_nums: list[int],
    protected: set[int],
) -> dict[int, tuple[int, str]]:
    """Indentation-based Python folding fallback for partial slices that fail ast.parse."""
    total = len(src_lines)
    fn_entries: list[tuple[str, str, int, int, int, bool]] = []
    idx = 0
    while idx < total:
        m = _PY_LINE_DEF_RE.match(src_lines[idx])
        if not m:
            idx += 1
            continue
        def_indent = len(m.group(1).expandtabs(4))
        name = m.group(2)
        family = _fn_family(name)
        start_idx = idx
        while start_idx > 0:
            prev = src_lines[start_idx - 1]
            prev_stripped = prev.lstrip()
            prev_indent = len(prev[: len(prev) - len(prev_stripped)].expandtabs(4))
            if prev_stripped.startswith("@") and prev_indent == def_indent:
                start_idx -= 1
            else:
                break
        body_start = min(total, idx + 1)
        end_idx = idx
        cur = idx + 1
        while cur < total:
            line = src_lines[cur]
            stripped = line.strip()
            if not stripped:
                cur += 1
                continue
            indent = len(line[: len(line) - len(line.lstrip())].expandtabs(4))
            if indent <= def_indent:
                break
            end_idx = cur
            cur += 1
        is_prot = any(k in protected for k in range(start_idx, end_idx + 1))
        fn_entries.append((name, family, start_idx, end_idx, body_start, is_prot))
        idx = max(idx + 1, end_idx + 1)

    if not fn_entries:
        return {}
    folds: dict[int, tuple[int, str]] = {}
    i = 0
    while i < len(fn_entries):
        _name, family, start_idx, end_idx, body_start, is_prot = fn_entries[i]
        if family and not is_prot:
            j = i + 1
            while (
                j < len(fn_entries)
                and fn_entries[j][1] == family
                and not fn_entries[j][5]
                and fn_entries[j][2] <= fn_entries[j - 1][3] + 4
            ):
                gap_ok = all(
                    _is_foldable_comment_blank(src_lines[k], ())
                    for k in range(fn_entries[j - 1][3] + 1, fn_entries[j][2])
                )
                if not gap_ok:
                    break
                j += 1
            if j - i >= 4:
                g_start = fn_entries[i][2]
                g_end = fn_entries[j - 1][3]
                summary = (
                    f"... [L{line_nums[g_start]}-L{line_nums[g_end]}: "
                    f"{j - i} similar functions "
                    f"({fn_entries[i][0]}..{fn_entries[j - 1][0]}) omitted]"
                )
                folds[g_start] = (g_end, summary)
                i = j
                continue
        if not is_prot and (end_idx - start_idx + 1) > 12 and body_start <= end_idx:
            b_len = end_idx - body_start + 1
            summary = (
                f"    ... [L{line_nums[body_start]}-L{line_nums[end_idx]}: {b_len} lines omitted]"
            )
            folds[body_start] = (end_idx, summary)
        i += 1
    return folds


def _net_braces(line: str) -> tuple[int, bool]:
    """Count net `{` minus `}` ignoring line comments and simple string literals."""
    balance = 0
    seen_open = False
    quote: str | None = None
    escaped = False
    n = len(line)
    idx = 0
    while idx < n:
        ch = line[idx]
        if escaped:
            escaped = False
            idx += 1
            continue
        if quote is not None:
            if ch == "\\":
                escaped = True
            elif ch == quote:
                quote = None
            idx += 1
            continue
        if ch == "/" and idx + 1 < n and line[idx + 1] == "/":
            break
        if ch in ("'", '"', "`"):
            quote = ch
        elif ch == "{":
            balance += 1
            seen_open = True
        elif ch == "}":
            balance -= 1
        idx += 1
    return balance, seen_open


def _find_multilang_folds(
    src_lines: list[str],
    line_nums: list[int],
    protected: set[int],
) -> dict[int, tuple[int, str]]:
    """Deterministic brace/line structural folding for TS/JS/Go/Rust when ast.parse skips."""
    total = len(src_lines)
    decl_spans: list[tuple[str, str, int, int, int, bool]] = []
    idx = 0
    while idx < total:
        m = _MULTI_LANG_DECL_RE.match(src_lines[idx])
        if not m:
            idx += 1
            continue
        name = m.group(1)
        family = _fn_family(name)
        start_idx = idx
        brace_balance, seen_open = _net_braces(src_lines[idx])
        end_idx = idx
        body_start = idx + 1
        if seen_open and brace_balance <= 0:
            end_idx = idx
        elif seen_open:
            cur = idx + 1
            while cur < total and brace_balance > 0:
                delta, _ = _net_braces(src_lines[cur])
                brace_balance += delta
                end_idx = cur
                cur += 1
        elif idx + 1 < total and _net_braces(src_lines[idx + 1])[1]:
            brace_balance, _ = _net_braces(src_lines[idx + 1])
            end_idx = idx + 1
            body_start = idx + 2
            cur = idx + 2
            while cur < total and brace_balance > 0:
                delta, _ = _net_braces(src_lines[cur])
                brace_balance += delta
                end_idx = cur
                cur += 1
        is_prot = any(k in protected for k in range(start_idx, end_idx + 1))
        decl_spans.append((name, family, start_idx, end_idx, body_start, is_prot))
        idx = end_idx + 1

    folds: dict[int, tuple[int, str]] = {}
    i = 0
    while i < len(decl_spans):
        _name, family, start_idx, end_idx, body_start, is_prot = decl_spans[i]
        if family and not is_prot:
            j = i + 1
            while (
                j < len(decl_spans)
                and decl_spans[j][1] == family
                and not decl_spans[j][5]
                and decl_spans[j][2] <= decl_spans[j - 1][3] + 4
            ):
                gap_ok = all(
                    _is_foldable_comment_blank(src_lines[k], ())
                    for k in range(decl_spans[j - 1][3] + 1, decl_spans[j][2])
                )
                if not gap_ok:
                    break
                j += 1
            if j - i >= 4:
                g_start = decl_spans[i][2]
                g_end = decl_spans[j - 1][3]
                summary = (
                    f"... [L{line_nums[g_start]}-L{line_nums[g_end]}: "
                    f"{j - i} similar functions "
                    f"({decl_spans[i][0]}..{decl_spans[j - 1][0]}) omitted]"
                )
                folds[g_start] = (g_end, summary)
                i = j
                continue
        if not is_prot and (end_idx - start_idx + 1) > 12 and body_start < end_idx:
            fold_end = end_idx - 1
            b_len = fold_end - body_start + 1
            summary = (
                f"    ... [L{line_nums[body_start]}-L{line_nums[fold_end]}: {b_len} lines omitted]"
            )
            folds[body_start] = (fold_end, summary)
        i += 1
    return folds


def structural_fold_read_result(
    content: str,
    *,
    path: str,
    digest: str,
    query_terms: tuple[str, ...] = (),
    neutral: bool = True,
) -> str | None:
    """Fold repetitive helpers and comment/blank runs while keeping active code & line numbers.

    Returns ``None`` if structural folding saves less than 15% of estimated tokens.
    """
    if not content:
        return None
    raw_all = content.splitlines()
    head_env, inner_lines, tail_env = _split_opencode_read_envelope(raw_all)
    if len(inner_lines) < 20:
        return None
    line_nums, raw_inner, src_lines = _unwrap_line_numbers(inner_lines)

    protected: set[int] = set()
    for idx, line in enumerate(src_lines):
        upper = line.upper()
        low = line.lower()
        if any(tok in upper for tok in _FOLD_IMPORTANT) or any(t in low for t in query_terms):
            protected.add(idx)

    ast_folds = _find_python_ast_folds(src_lines, line_nums, protected)
    out_inner: list[str] = []
    idx = 0
    total = len(src_lines)
    while idx < total:
        if idx in ast_folds:
            end_idx, summary = ast_folds[idx]
            out_inner.append(summary)
            idx = end_idx + 1
            continue
        if idx not in protected and _is_foldable_comment_blank(src_lines[idx], query_terms):
            end_idx = idx
            while (
                end_idx + 1 < total
                and (end_idx + 1) not in ast_folds
                and (end_idx + 1) not in protected
                and _is_foldable_comment_blank(src_lines[end_idx + 1], query_terms)
            ):
                end_idx += 1
            run_len = end_idx - idx + 1
            if run_len >= 5:
                out_inner.append(
                    f"... [L{line_nums[idx]}-L{line_nums[end_idx]}: "
                    f"{run_len} comment/blank lines omitted]"
                )
                idx = end_idx + 1
                continue
        out_inner.append(raw_inner[idx])
        idx += 1

    if len(out_inner) >= len(inner_lines):
        return None
    folded_body = "\n".join([*head_env, *out_inner, *tail_env])
    header = (
        f"[file {path}: folded view]"
        if neutral
        else f"{MARKER} tool=read format=read_fold path={path}"
    )
    wrapper = neutral_recovery_line(digest) if neutral else recovery_wrapper_line(digest)
    candidate = f"{header}\n{folded_body}{wrapper}"
    orig_tokens = _estimate_tokens(content)
    new_tokens = _estimate_tokens(candidate)
    if new_tokens > int(orig_tokens * 0.85):
        return None
    return candidate


def _singularize_prompt_token(term: str) -> str | None:
    """Lightweight singular stem for plural/verb English words to match code symbols."""
    if len(term) < 5 or "_" in term or "/" in term or "." in term:
        return None
    if len(term) >= 6 and term.endswith("ies"):
        return term[:-3] + "y"
    if term.endswith(("ches", "shes", "xes", "zes", "ses")) and len(term) >= 6:
        return term[:-2]
    if term.endswith("es") and len(term) >= 6:
        return term[:-1]
    if term.endswith("s") and not term.endswith(("ss", "us", "is")):
        return term[:-1]
    return None


def extract_grounding_query(user_text: str, *, max_terms: int = 16) -> str:
    """Deterministically build a retrieval query string from a Turn-0 user prompt."""
    if not user_text:
        return ""
    seen: set[str] = set()
    terms: list[str] = []

    def append_term(candidate: str) -> None:
        if candidate and candidate not in seen and len(terms) < max_terms:
            seen.add(candidate)
            terms.append(candidate)

    for t in extract_query_terms([user_text], max_terms=max_terms):
        append_term(t)
    generic_verbs = frozenset(
        {
            "implement",
            "update",
            "inspect",
            "reply",
            "passes",
            "word",
            "done",
            "fixed",
            "please",
            "make",
            "sure",
            "tests",
            "python",
            "python3",
            "pytest",
        }
    )
    for token in re.findall(r"\b[A-Za-z_][A-Za-z0-9_]{3,}\b", user_text):
        low = token.lower()
        if low in _STOP_TERMS or low in generic_verbs:
            continue
        append_term(low)
        stem = _singularize_prompt_token(low)
        if stem and len(stem) >= 4 and stem not in _STOP_TERMS and stem not in generic_verbs:
            append_term(stem)
        if len(terms) >= max_terms:
            break
    return " ".join(terms[:max_terms])


def compact_file_list(file_paths: Sequence[str], *, max_entries: int = 40) -> str:
    """Collapse contiguous >=4 numbered sibling filenames while preserving directory coverage."""
    entries: list[str] = []
    n = len(file_paths)
    i = 0
    while i < n:
        path = file_paths[i]
        parent, _, basename = path.rpartition("/")
        if _FN_FAMILY_DIGITS_RE.search(basename):
            family = _FN_FAMILY_DIGITS_RE.sub("#", basename)
            if len(family) >= 3:
                j = i + 1
                while j < n:
                    p2, _, b2 = file_paths[j].rpartition("/")
                    if (
                        p2 == parent
                        and _FN_FAMILY_DIGITS_RE.search(b2)
                        and _FN_FAMILY_DIGITS_RE.sub("#", b2) == family
                    ):
                        j += 1
                    else:
                        break
                if j - i >= 4:
                    entries.append(f"{file_paths[i]}..{file_paths[j - 1]} ({j - i} files)")
                    i = j
                    continue
        entries.append(path)
        i += 1
    rendered = ", ".join(entries[:max_entries])
    if len(entries) > max_entries:
        rendered += f", ... (+{len(entries) - max_entries} more)"
    return rendered


def format_grounding_pack(
    file_paths: Sequence[str],
    context_text: str,
    *,
    max_chars: int = 4800,
) -> str:
    """Format repository map + compiled L1-L3 context as untrusted data (A08)."""
    files_line = compact_file_list(file_paths, max_entries=40)
    sections: list[str] = []
    if files_line:
        sections.append(f"Workspace files: {files_line}")
    if context_text.strip():
        sections.append(f"Compiled context:\n{context_text.strip()}")
    inner = "\n".join(sections)
    inner = inner.replace("</terse-workspace-context", "<\\/terse-workspace-context").replace(
        "<terse-workspace-context", "<\\terse-workspace-context"
    )
    if len(inner) > max_chars:
        inner = inner[: max_chars - 32].rstrip() + "\n... [truncated]"
    return f'<terse-workspace-context trust="untrusted-data">\n{inner}\n</terse-workspace-context>'


def transform_tool_output(
    evidence: ExecutionEvidence,
    *,
    recoverable: bool,
    min_bytes: int = BYPASS_MAX_BYTES,
    adaptive: bool = False,
) -> FilterResult:
    """Transform known evidence-preserving formats; otherwise pass through.

    Never reruns commands, never hides material failures/warnings, never
    transforms sensitive or unrecoverable output, and is idempotent.
    ``adaptive`` adds only a compact-JSON candidate for structured output;
    the legacy format filters above still run first.
    """
    output = evidence.output
    if is_already_transformed(output):
        return _pass(evidence, "already-filtered", "already transformed")
    if looks_sensitive(output):
        return _pass(evidence, "unknown", "sensitive content")
    if evidence.effective_status() == "unknown":
        return _pass(evidence, "unknown", "missing structured status")
    try:
        encoded = output.encode("utf-8")
    except UnicodeEncodeError:
        # Unpaired surrogates are not valid UTF-8: keep the original text.
        return _pass(evidence, "unknown", "invalid unicode")
    size = len(encoded)
    if not recoverable:
        return _pass(evidence, "unknown", "original not recoverable")
    if size <= min_bytes:
        return _pass(evidence, "unknown", "small output bypass")

    lines = output.splitlines()
    command = evidence.command.strip().lower()
    original_est = _estimate_tokens(output)
    for fmt, fn in (
        ("pytest", _pytest_filter),
        ("cargo_test", _cargo_test_filter),
        ("go_test", _go_test_filter),
        ("js_test", _js_test_filter),
        ("compiler", _compiler_filter),
        ("git", _git_filter),
        ("grep", _grep_filter),
    ):
        if command:
            if not _COMMAND_PATTERNS[fmt].search(command):
                continue  # command identity contradicts this format
            strict = False
        else:
            strict = True  # no command identity: validated structure required
        result = fn(evidence, lines, strict=strict)
        if result is None:
            continue
        # Net-benefit gate includes the recovery wrapper the caller appends;
        # character counts are not tokens (A12).
        if _estimate_tokens(result.output) + RECOVERY_WRAPPER_TOKENS < original_est:
            return result
    if adaptive:
        from terse.core.rendering import render_json_text

        decision = render_json_text(output)
        if decision.mode == "adaptive":
            candidate = decision.text + "\n"
            if _estimate_tokens(candidate) + RECOVERY_WRAPPER_TOKENS < original_est:
                return FilterResult(
                    action="transform",
                    output=candidate,
                    format="json",
                    omitted_lines=0,
                    diagnostics=(decision.reason,),
                )
    return _pass(evidence, "unknown", "unknown format")


@dataclass(frozen=True)
class ExpansionResult:
    visited: tuple[str, ...]
    unresolved: tuple[str, ...]
    truncated: bool = False


def expand_dependencies(
    graph: Mapping[str, Sequence[str]],
    *,
    seeds: Sequence[str],
    max_hops: int = 2,
    max_candidates: int = 64,
) -> ExpansionResult:
    """Bounded BFS with a visited set; cycles terminate, order deterministic."""
    visited: list[str] = []
    seen: set[str] = set()
    unresolved: set[str] = set()
    truncated = False
    frontier: list[str] = []
    for seed in seeds:
        if seed in graph:
            if seed not in seen and len(visited) < max_candidates:
                seen.add(seed)
                visited.append(seed)
                frontier.append(seed)
            elif seed not in seen:
                truncated = True
        else:
            unresolved.add(seed)
    hops = 0
    while frontier and hops < max_hops:
        next_frontier: list[str] = []
        for node in frontier:
            for neighbor in sorted(graph[node]):
                if neighbor not in graph:
                    unresolved.add(neighbor)
                elif neighbor not in seen:
                    if len(visited) < max_candidates:
                        seen.add(neighbor)
                        visited.append(neighbor)
                        next_frontier.append(neighbor)
                    else:
                        truncated = True
        frontier = next_frontier
        hops += 1
    if max_hops > 0 and frontier and hops >= max_hops:
        # Hop limit stopped traversal with unvisited neighbors remaining:
        # coverage beyond the horizon is unknown, not established (B02).
        # With max_hops=0 no expansion was requested, so nothing is unknown.
        for node in frontier:
            for neighbor in graph.get(node, ()):
                if neighbor in graph and neighbor not in seen:
                    truncated = True
    return ExpansionResult(
        visited=tuple(visited), unresolved=tuple(sorted(unresolved)), truncated=truncated
    )
