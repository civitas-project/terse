"""Optimization core: evidence filters, admission, traversal (ARCH §5, §7)."""

from hypothesis import given, settings
from hypothesis import strategies as st

from terse.core.optimization import (
    MARKER,
    ExecutionEvidence,
    expand_dependencies,
    looks_sensitive,
    should_bypass,
    transform_tool_output,
)


def evidence(
    output: str, tool: str = "bash", exit_code: int | None = 1, **kw: object
) -> ExecutionEvidence:
    return ExecutionEvidence(tool=tool, output=output, exit_code=exit_code, **kw)  # type: ignore[arg-type]


# >1 KiB so the small-output bypass (ARCH §5) does not apply.
PYTEST_FAIL = (
    """============================= test session starts ==============================
collected 100 items
"""
    + "\n".join("tests/test_pad.py ....." for _ in range(30))
    + """
tests/test_session_pad.py ....................

tests/test_a.py .F
tests/test_b.py F

=================================== FAILURES ===================================
________________________________ test_alloc ________________________________
tests/test_a.py:42: AssertionError
assert allocate(128) == 112
E       assert 112 == 128

------------------------------ Captured log call ------------------------------
INFO worker started

==================================== short test summary info ============================
FAILED tests/test_a.py::test_alloc - assert 112 == 128
FAILED tests/test_b.py::test_other - ValueError: boom
========================= 2 failed, 1 passed in 0.42s =========================
"""
)


def test_pytest_failure_evidence_preserved_when_reducible() -> None:
    result = transform_tool_output(evidence(PYTEST_FAIL, exit_code=1), recoverable=True)
    assert result.action == "transform"
    assert result.format == "pytest"
    assert "test_alloc" in result.output
    assert "112 == 128" in result.output or "expected" in result.output.lower()
    assert "2 failed" in result.output
    assert "exit=1" in result.output
    assert result.omitted_lines > 0


def test_pytest_all_pass_collapses_but_keeps_warnings() -> None:
    output = (
        "tests/test_a.py ....\n"
        + "\n".join("tests/test_pad.py ....." for _ in range(60))
        + "\n=============================== warnings summary ===============================\n"
        "tests/test_a.py::test_x\n"
        "  DeprecationWarning: old thing\n"
        "======================= 4 passed, 1 warning in 0.10s =======================\n"
    )
    result = transform_tool_output(evidence(output, exit_code=0), recoverable=True)
    assert result.action == "transform"
    assert "4 passed" in result.output
    assert "DeprecationWarning" in result.output


def test_unknown_format_passes_through_unchanged() -> None:
    output = "some custom tool output\n" * 100
    result = transform_tool_output(evidence(output), recoverable=True)
    assert result.action == "pass"
    assert result.output == output


def test_unrecoverable_output_passes_through() -> None:
    result = transform_tool_output(evidence(PYTEST_FAIL), recoverable=False)
    assert result.action == "pass"
    assert result.output == PYTEST_FAIL


def test_small_output_bypasses() -> None:
    assert should_bypass(original_bytes=512, recoverable=True, supported=True, sensitive=False)
    assert not should_bypass(original_bytes=4096, recoverable=True, supported=True, sensitive=False)
    assert should_bypass(original_bytes=4096, recoverable=False, supported=True, sensitive=False)
    assert should_bypass(original_bytes=4096, recoverable=True, supported=False, sensitive=False)
    assert should_bypass(original_bytes=4096, recoverable=True, supported=True, sensitive=True)


def test_sensitive_output_passes_and_is_detected() -> None:
    secret = "-----BEGIN PRIVATE KEY-----\nMIIB\n" * 30
    assert looks_sensitive(secret)
    result = transform_tool_output(evidence(secret), recoverable=True)
    assert result.action == "pass"


def test_sensitive_prefilters_preserve_every_verdict() -> None:
    from terse.core import optimization

    corpus = [
        "",
        "ordinary text " * 100,
        "-----BEGIN RSA PRIVATE KEY-----",
        "-----BEGIN OPENSSH PRIVATE KEY-----",
        "AKIAABCDEFGHIJKLMNOP",
        "ghp_" + "a" * 30,
        "gho_" + "b" * 25,
        "xoxb-1234567890-abc",
        "password = hunter2",
        "PASSWORD: hunter2",
        "api_key=abcd1234",
        "api-key: abcd1234",
        "access_token: abcd1234",
        "secret=abcd1234",
        "Bearer abcdefghijklmnopqrstuvwxyz",
        "bearer abcdefghijklmnopqrstuvwxyz",
        "my password is hunter2",
        "secret",
        "x" * 10_000,
    ]
    for text in corpus:
        expected = any(pattern.search(text) for pattern in optimization._SENSITIVE_PATTERNS)
        assert optimization.looks_sensitive(text) is expected, text[:40]


def test_double_transformation_is_idempotent() -> None:
    once = transform_tool_output(evidence(PYTEST_FAIL), recoverable=True)
    assert once.action == "transform"
    twice = transform_tool_output(evidence(once.output), recoverable=True)
    assert twice.action == "pass"
    assert twice.output.startswith(MARKER)


def test_changed_attempt_status_changes_output_not_suppressed_by_hash() -> None:
    output = PYTEST_FAIL.replace("2 failed", "3 failed")
    result = transform_tool_output(evidence(output), recoverable=True)
    assert result.action == "transform"
    assert "3 failed" in result.output


def test_compiler_preserves_all_errors_and_warnings() -> None:
    lines = ["note: building"] * 120
    lines += [
        "src/a.c:10:5: error: expected ';' before '}'",
        "src/a.c:12:1: warning: unused variable 'x'",
        "src/b.c:3:9: error: implicit declaration",
    ]
    output = "\n".join(lines) + "\n"
    result = transform_tool_output(evidence(output, exit_code=1), recoverable=True)
    assert result.action == "transform"
    assert result.format == "compiler"
    assert "expected ';'" in result.output
    assert "unused variable" in result.output
    assert "implicit declaration" in result.output


def test_git_status_entries_preserved() -> None:
    output = "\n".join(
        [
            " M src/a.py",
            "?? src/new.py",
            "D  src/old.py",
        ]
        + [f" M src/generated_{i:03d}.py" for i in range(600)]
    )
    result = transform_tool_output(evidence(output, exit_code=0), recoverable=True)
    assert result.action == "transform"
    assert result.format == "git"
    assert "src/new.py" in result.output
    assert "src/generated_599.py" in result.output


def test_missing_status_unknown_format_passes() -> None:
    output = "FAILED tests/test_a.py::test_x\n" * 100
    ev = ExecutionEvidence(tool="bash", output=output, exit_code=None, status="unknown")
    result = transform_tool_output(ev, recoverable=True)
    assert result.action == "pass"


def test_expand_dependencies_cycles_and_bounds() -> None:
    graph = {
        "a": ("b",),
        "b": ("a", "c"),
        "c": ("b",),
        "d": ("missing",),
    }
    result = expand_dependencies(graph, seeds=("a",), max_hops=4, max_candidates=64)
    assert set(result.visited) == {"a", "b", "c"}
    bounded = expand_dependencies(graph, seeds=("a", "d"), max_hops=1, max_candidates=2)
    assert len(bounded.visited) <= 2
    assert bounded.unresolved == ("missing",) or "missing" in bounded.unresolved


def test_expand_dependencies_zero_hops_is_not_truncation() -> None:
    # No expansion was requested: the frontier is not a coverage loss.
    result = expand_dependencies({"a": ("b",), "b": ()}, seeds=("a",), max_hops=0)
    assert result.visited == ("a",)
    assert result.truncated is False


@given(
    st.dictionaries(
        st.text(alphabet="abcd", min_size=1, max_size=2),
        st.lists(st.text(alphabet="abcd", min_size=1, max_size=2), max_size=4),
        max_size=6,
    )
)
@settings(max_examples=50, deadline=None)
def test_expand_dependencies_always_terminates(graph):
    result = expand_dependencies(graph, seeds=tuple(graph)[:1], max_hops=3, max_candidates=16)
    assert len(result.visited) <= 16
    assert len(set(result.visited)) == len(result.visited)
