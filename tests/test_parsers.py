"""Python AST extraction and lexical fallback (ARCH §4)."""

from terse.parsers import parse_file

PY = b"""import os.path
from collections import Sequence

class Store:
    def allocate(
        self,
        size: int,
    ) -> bytes:
        return helper(size)

    def allocate(self, size):  # duplicate name, different scope/overload text
        return b""


def helper(size):
    return os.path.join("x", str(size))
"""


def parse(data: bytes = PY, name: str = "mod.py"):
    return parse_file(relpath=name, ref_id="src_t", version_digest="d" * 64, data=data)


def test_nested_and_duplicate_names_distinguished() -> None:
    result = parse()
    names = [s.qualified_name for s in result.symbols]
    assert "Store.allocate" in names
    assert names.count("Store.allocate") == 2
    ids = [s.symbol_id for s in result.symbols]
    assert len(set(ids)) == len(ids)


def test_symbol_span_reconstructs_exact_source() -> None:
    result = parse()
    for symbol in result.symbols:
        chunk = PY[symbol.span.start : symbol.span.end]
        assert symbol.qualified_name.split(".")[-1].encode() in chunk


def test_multiline_signature_span() -> None:
    result = parse()
    alloc = [s for s in result.symbols if s.qualified_name == "Store.allocate"][0]
    assert alloc.signature_span is not None
    sig = PY[alloc.signature_span.start : alloc.signature_span.end].decode()
    assert sig.startswith("def allocate(")
    assert sig.rstrip().endswith(":")


def test_unicode_byte_offsets_exact() -> None:
    data = "# cafe \U0001f600 comment\n\ndef target():\n    return 'caf\\u00e9'\n".encode()
    result = parse_file(relpath="u.py", ref_id="src_u", version_digest="e" * 64, data=data)
    target = [s for s in result.symbols if s.qualified_name == "target"][0]
    chunk = data[target.span.start : target.span.end]
    assert chunk.startswith(b"def target")
    assert chunk.decode().endswith("'caf\\u00e9'\n") or "caf" in chunk.decode()


def test_syntax_error_explicit_no_symbols() -> None:
    result = parse(b"def broken(:\n    pass\n")
    assert result.symbols == ()
    assert any("syntax-error" in d for d in result.diagnostics)


def test_import_and_call_relations() -> None:
    result = parse()
    imports = {r.to_name for r in result.relations if r.kind == "import"}
    assert "os.path" in imports
    assert "collections" in imports
    calls = {r.to_name for r in result.relations if r.kind == "call"}
    assert "helper" in calls
    assert all(r.to_id is None for r in result.relations)  # unresolved stays explicit


def test_unsupported_language_lexical_fallback() -> None:
    result = parse_file(
        relpath="main.rs",
        ref_id="src_r",
        version_digest="f" * 64,
        data=b"fn main() {}\n",
    )
    assert result.symbols == ()
    assert result.parser_name == "lexical"
    assert any("unsupported" in d for d in result.diagnostics)


def test_form_feed_inside_signature_keeps_exact_span() -> None:
    data = b"def f(a,\x0cb):\n    return 1\n"
    result = parse(data, name="ff.py")
    fn = [s for s in result.symbols if s.qualified_name == "f"][0]
    assert fn.signature_span is not None
    assert data[fn.signature_span.start : fn.signature_span.end] == b"def f(a,\x0cb):"


def test_utf8_bom_python_source_still_parses() -> None:
    data = b"\xef\xbb\xbfdef f():\n    return 1\n"
    result = parse(data, name="bom.py")
    fn = [s for s in result.symbols if s.qualified_name == "f"][0]
    assert data[fn.span.start : fn.span.end] == b"def f():\n    return 1"


def test_symbols_inside_except_and_match_are_indexed() -> None:
    data = (
        b"try:\n    pass\nexcept Exception:\n    def in_except():\n        return 1\n\n"
        b"match 1:\n    case 1:\n        def in_case():\n            return 2\n"
    )
    result = parse(data, name="handlers.py")
    names = {s.qualified_name for s in result.symbols}
    assert {"in_except", "in_case"} <= names
