"""Source parsers: Python AST extraction plus lexical fallback.

No source code is executed while parsing. Syntax errors and unsupported
languages stay explicit; unresolved imports/calls remain unresolved.
"""

from __future__ import annotations

import ast
import re
from dataclasses import dataclass
from pathlib import PurePosixPath

from terse.core.information import Relation, SourceSpan, SymbolRecord

PARSER_VERSION = "python-ast-1"


def _walk_shallow(node: ast.AST) -> list[ast.AST]:
    """Walk a function body without descending into nested defs/classes."""
    found: list[ast.AST] = []
    stack: list[ast.AST] = list(ast.iter_child_nodes(node))
    while stack:
        current = stack.pop()
        if isinstance(current, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        found.append(current)
        stack.extend(ast.iter_child_nodes(current))
    return found


@dataclass(frozen=True)
class ParseResult:
    symbols: tuple[SymbolRecord, ...] = ()
    relations: tuple[Relation, ...] = ()
    parser_name: str = "lexical"
    parser_version: str = "lexical-1"
    diagnostics: tuple[str, ...] = ()


def _line_offsets(data: bytes) -> list[int]:
    offsets = [0]
    offsets.extend(match.end() for match in re.finditer(b"\n", data))
    return offsets


def _pos(offsets: list[int], lineno: int, col: int, *, first_line_shift: int = 0) -> int:
    return offsets[lineno - 1] + col + (first_line_shift if lineno == 1 else 0)


def expected_parser_version(relpath: str, encoding: str) -> str:
    """Parser version a fresh parse of this file would record (IDX-1)."""
    if PurePosixPath(relpath).suffix.lower() == ".py" and encoding == "utf-8":
        return PARSER_VERSION
    return "lexical-1"


def _signature_end_line(text: str, lines: list[str], start_line: int) -> int:
    """Line of the header colon, via tokenize (strings/comments respected).

    Tokenizes only from ``start_line`` onward so complexity stays O(lines)
    rather than O(symbols * lines). Falls back to the heuristic if tokenization fails.
    """
    import tokenize

    _ = text
    tail_slice = lines[start_line - 1 :]
    if not tail_slice:
        return start_line
    position = 0

    def readline() -> str:
        # Lazily reproduce "\n".join(tail_slice) for tokenize: newline between
        # lines, none after the last. Tokenization stops at the signature
        # colon, so the rest of the file is never copied or scanned.
        nonlocal position
        if position >= len(tail_slice):
            return ""
        line = tail_slice[position]
        position += 1
        return line + ("\n" if position < len(tail_slice) else "")

    try:
        depth = 0
        seen_def = False
        for tok in tokenize.generate_tokens(readline):
            if not seen_def:
                if tok.type == tokenize.NAME and tok.string in ("def", "class", "async"):
                    seen_def = True
                continue
            if tok.type == tokenize.OP:
                if tok.string in "([{":
                    depth += 1
                elif tok.string in ")]}":
                    depth -= 1
                elif tok.string == ":" and depth == 0:
                    return start_line + tok.end[0] - 1
        return start_line
    except (tokenize.TokenError, IndentationError, SyntaxError):
        depth = 0
        seen_open = False
        for index in range(start_line - 1, len(lines)):
            line = lines[index]
            for ch in line:
                if ch in "([{":
                    depth += 1
                    seen_open = True
                elif ch in ")]}":
                    depth -= 1
            if seen_open and depth <= 0 and line.rstrip().endswith(":"):
                return index + 1
            if not seen_open and line.rstrip().endswith(":"):
                return index + 1
        return start_line


def parse_python(*, relpath: str, ref_id: str, version_digest: str, data: bytes) -> ParseResult:
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError:
        return ParseResult(
            parser_name="lexical",
            diagnostics=("unsupported: non-UTF-8 Python source, lexical fallback",),
        )
    # A UTF-8 BOM is legal Python but ast.parse rejects it as a non-printable
    # character. Strip it for parsing and shift first-line byte positions back.
    bom_bytes = 0
    if text.startswith("\ufeff"):
        text = text[1:]
        bom_bytes = len("\ufeff".encode("utf-8"))
    try:
        tree = ast.parse(text, filename=relpath)
    except SyntaxError as exc:
        return ParseResult(
            parser_name="python-ast",
            parser_version=PARSER_VERSION,
            diagnostics=(f"syntax-error: {exc.msg} at line {exc.lineno}",),
        )

    offsets = _line_offsets(data)
    # \n-based lines, matching _line_offsets: str.splitlines() also splits on
    # \x0c, \x85, \u2028... and would desynchronize line numbers from offsets.
    lines = text.split("\n")
    symbols: list[SymbolRecord] = []
    relations: list[Relation] = []
    module_id = f"{ref_id}:<module>"

    def make_symbol(
        node: ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef,
        qualified: str,
        kind: str,
    ) -> SymbolRecord:
        start = _pos(offsets, node.lineno, node.col_offset, first_line_shift=bom_bytes)
        end_line = node.end_lineno or node.lineno
        end_col = node.end_col_offset or 0
        end = _pos(offsets, end_line, end_col, first_line_shift=bom_bytes)
        span = SourceSpan(
            ref_id=ref_id,
            version_digest=version_digest,
            start=start,
            end=end,
            line_start=node.lineno,
            line_end=end_line,
        )
        sig_end_line = _signature_end_line(text, lines, node.lineno)
        if sig_end_line == end_line:
            sig_end = end
        else:
            # end of signature line, excluding the newline
            sig_end = (
                offsets[sig_end_line - 1]
                + len(lines[sig_end_line - 1].encode("utf-8"))
                + (bom_bytes if sig_end_line == 1 else 0)
            )
        signature = SourceSpan(
            ref_id=ref_id,
            version_digest=version_digest,
            start=start,
            end=sig_end,
            line_start=node.lineno,
            line_end=sig_end_line,
        )
        return SymbolRecord(
            symbol_id=f"{ref_id}:{qualified}:{start}",
            ref_id=ref_id,
            qualified_name=qualified,
            kind=kind,
            span=span,
            language="python",
            parser_version=PARSER_VERSION,
            signature_span=signature,
        )

    def visit(body: list[ast.stmt], prefix: str, in_class: bool) -> None:
        for node in body:
            if isinstance(node, ast.ClassDef):
                qualified = f"{prefix}{node.name}"
                symbol = make_symbol(node, qualified, "class")
                symbols.append(symbol)
                visit(node.body, qualified + ".", in_class=True)
            elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                qualified = f"{prefix}{node.name}"
                kind = "method" if in_class else "function"
                symbol = make_symbol(node, qualified, kind)
                symbols.append(symbol)
                # relations from this symbol (nested defs blamed on themselves)
                for sub in _walk_shallow(node):
                    if isinstance(sub, ast.Call):
                        target = None
                        func = sub.func
                        if isinstance(func, ast.Name):
                            target = func.id
                        elif isinstance(func, ast.Attribute):
                            parts: list[str] = []
                            cur: ast.expr = func
                            while isinstance(cur, ast.Attribute):
                                parts.append(cur.attr)
                                cur = cur.value
                            if isinstance(cur, ast.Name):
                                parts.append(cur.id)
                            target = ".".join(reversed(parts))
                        if target:
                            relations.append(
                                Relation(
                                    from_id=symbol.symbol_id,
                                    to_name=target,
                                    kind="call",
                                    confidence="inferred",
                                    provenance="ast-call-name",
                                )
                            )
                visit(node.body, qualified + ".", in_class=False)
            else:
                for child in ast.iter_child_nodes(node):
                    if isinstance(child, ast.stmt):
                        visit([child], prefix, in_class)
                    elif isinstance(child, ast.ExceptHandler):
                        # except handlers are not statements: recurse manually
                        visit(child.body, prefix, in_class)
                    elif isinstance(child, ast.match_case):
                        # match cases are not statements either
                        visit(child.body, prefix, in_class)

    visit(tree.body, "", in_class=False)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                relations.append(
                    Relation(
                        from_id=module_id,
                        to_name=alias.name,
                        kind="import",
                        confidence="exact",
                        provenance="ast-import",
                    )
                )
        elif isinstance(node, ast.ImportFrom):
            module = ("." * node.level) + (node.module or "")
            relations.append(
                Relation(
                    from_id=module_id,
                    to_name=module,
                    kind="import",
                    confidence="exact",
                    provenance="ast-import",
                )
            )

    relations.sort(key=lambda r: (r.from_id, r.kind, r.to_name))
    return ParseResult(
        symbols=tuple(symbols),
        relations=tuple(relations),
        parser_name="python-ast",
        parser_version=PARSER_VERSION,
    )


def parse_file(*, relpath: str, ref_id: str, version_digest: str, data: bytes) -> ParseResult:
    suffix = PurePosixPath(relpath).suffix.lower()
    if suffix == ".py":
        return parse_python(
            relpath=relpath, ref_id=ref_id, version_digest=version_digest, data=data
        )
    return ParseResult(
        parser_name="lexical",
        diagnostics=(f"unsupported language {suffix or '(none)'}: lexical fallback",),
    )
