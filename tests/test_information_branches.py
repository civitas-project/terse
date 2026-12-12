"""Branch-complete authorization/admission tests (mutation-hardening).

Added after targeted mutmut runs showed survivors concentrated in
is_secret_relpath / decide_relpath string-handling branches.
"""

from __future__ import annotations

from pathlib import Path

import pytest

from terse.core.context import (
    BudgetedItem,
    Candidate,
    admit_items,
    merge_spans,
    rank_candidates,
)
from terse.core.information import (
    AuthorizationPolicy,
    Decision,
    SourceRef,
    SourceSpan,
    authorization_policy_for,
    is_secret_relpath,
    make_ref_id,
    make_workspace_id,
)
from terse.core.optimization import expand_dependencies

SECRET_TRUE = [
    ".env",
    ".env.local",
    "prod.env",
    ".ENV",
    ".envrc",
    "auth.json",
    "id_rsa",
    "sub/dir/id_ed25519",
    "id_ecdsa",
    "id_dsa",
    "credentials",
    "credentials.json",
    "credentials.txt",
    ".netrc",
    ".aws/config",
    "key.pem",
    "private.key",
    "cert.p12",
    "store.pfx",
    "vault.kdbx",
    "app_secret.yaml",
    "app_secret.yml",
    "app_secret.txt",
    "secret.json",
    "db_secret.env",
    "x\\.git\\config",
    "a\\id_rsa",
    "mycredentials",
    ".git/config",
    "a/.git/objects/x",
    "dir\\.env",
    "./.env",
    "a//.env",
    "sub\\secret.yaml",
]

SECRET_FALSE = [
    "",
    ".",
    "src/main.py",
    ".env.example",
    "env.py",
    "secret.py",
    "id_rsa.pub",
    "cert.pem.pub",
    "notes.txt",
    "src/secretary.py",
]


@pytest.mark.parametrize("relpath", SECRET_TRUE)
def test_secret_relpath_true(relpath: str) -> None:
    assert is_secret_relpath(relpath) is True


@pytest.mark.parametrize("relpath", SECRET_FALSE)
def test_secret_relpath_false(relpath: str) -> None:
    assert is_secret_relpath(relpath) is False


def test_decide_relpath_branches() -> None:
    policy = authorization_policy_for(Path("/ws"))
    assert policy.decide_relpath("src/main.py") is Decision.ALLOW
    assert policy.decide_relpath("../escape.py") is Decision.DENY
    assert policy.decide_relpath("a/../b.py") is Decision.DENY
    assert policy.decide_relpath("..\\escape.py") is Decision.DENY
    assert policy.decide_relpath("/etc/passwd") is Decision.DENY
    assert policy.decide_relpath("") is Decision.DENY
    assert policy.decide_relpath(".") is Decision.DENY
    assert policy.decide_relpath(".env") is Decision.DENY
    assert policy.decide_relpath("a.py", has_symlink_component=True) is Decision.DENY
    permissive = AuthorizationPolicy(root=Path("/ws"), allow_symlinks=True)
    assert permissive.decide_relpath("a.py", has_symlink_component=True) is Decision.ALLOW


def test_policy_identity_helpers() -> None:
    policy = authorization_policy_for(Path("/ws"), policy_version=3, allow_symlinks=True)
    assert policy.policy_version == 3
    assert policy.allow_symlinks is True
    assert policy.root.is_absolute()

    ws1 = make_workspace_id(Path("/one"))
    ws2 = make_workspace_id(Path("/two"))
    assert ws1.startswith("ws_") and len(ws1) == 27
    assert ws1 == make_workspace_id(Path("/one"))
    assert ws1 != ws2

    ref = make_ref_id(ws1, "src/main.py")
    assert ref.startswith("src_") and len(ref) == 28
    assert ref == make_ref_id(ws1, "src/main.py")
    assert ref != make_ref_id(ws1, "src/other.py")
    assert ref != make_ref_id(ws2, "src/main.py")


def test_authorization_policy_defaults_and_scope() -> None:
    from terse.core.information import WorkspaceScope

    default_policy = authorization_policy_for(Path("/ws"))
    assert default_policy.policy_version == 1
    assert default_policy.allow_symlinks is False
    scope = WorkspaceScope.from_root(Path("/some/ws"), policy_version=5)
    assert scope.policy_version == 5
    assert scope.root.is_absolute()
    assert scope.workspace_id == make_workspace_id(Path("/some/ws").absolute())
    default_scope = WorkspaceScope.from_root(Path("/some/ws"))
    assert default_scope.policy_version == 1


def test_source_span_validation() -> None:
    with pytest.raises(ValueError, match="invalid byte span"):
        SourceSpan("r", "v", start=-1, end=5, line_start=1, line_end=1)
    with pytest.raises(ValueError, match="invalid byte span"):
        SourceSpan("r", "v", start=10, end=5, line_start=1, line_end=1)
    ok = SourceSpan("r", "v", start=5, end=5, line_start=1, line_end=1)
    assert ok.start == ok.end == 5


def test_source_ref_recovery_status() -> None:
    base = dict(ref_id="src_x", workspace_id="ws_x", relpath="a.py", kind="code", encoding="utf-8")
    assert SourceRef(version_digest="abc", **base).recovery_status() == "available"
    assert SourceRef(version_digest="", **base).recovery_status() == "unavailable"


def _span(start: int, end: int, version: str = "v1") -> SourceSpan:
    return SourceSpan(
        ref_id="src_1", version_digest=version, start=start, end=end, line_start=1, line_end=2
    )


def test_merge_spans_adjacency_gap_and_versions() -> None:
    merged = merge_spans([_span(0, 10), _span(10, 20)])
    assert [(s.start, s.end) for s in merged] == [(0, 20)]
    merged = merge_spans([_span(0, 10), _span(11, 20)])
    assert [(s.start, s.end) for s in merged] == [(0, 10), (11, 20)]
    merged = merge_spans([_span(0, 10), _span(5, 15, version="v2")])
    assert len(merged) == 2
    merged = merge_spans([_span(0, 10), _span(0, 10)])
    assert [(s.start, s.end) for s in merged] == [(0, 10)]


def test_rank_tiebreaks_stable() -> None:
    cands = [
        Candidate("r2", "b.py", "fn", "lexical", lexical_count=5),
        Candidate("r1", "a.py", "fn", "lexical", lexical_count=5),
        Candidate("r3", "a.py", "aaa", "lexical", lexical_count=5),
    ]
    ranked = rank_candidates(cands)
    assert [c.ref_id for c in ranked] == ["r3", "r1", "r2"]


def test_admit_items_mandatory_first_and_boundary() -> None:
    items = [
        BudgetedItem("opt", 10),
        BudgetedItem("mand", 10, mandatory=True),
    ]
    admitted, omitted = admit_items(items, budget_tokens=10)
    assert [i.item_id for i in admitted] == ["mand"]
    assert [o.item_id for o in omitted] == ["opt"]
    admitted, omitted = admit_items([BudgetedItem("exact", 10)], budget_tokens=10)
    assert [i.item_id for i in admitted] == ["exact"]
    assert omitted == []
    admitted, omitted = admit_items(items, budget_tokens=None)
    assert len(admitted) == 2 and omitted == []


def test_expand_dependencies_bounds_and_cycles() -> None:
    graph = {"a": ("b",), "b": ("a", "c"), "c": ()}
    result = expand_dependencies(graph, seeds=("a",), max_hops=5, max_candidates=10)
    assert result.visited == ("a", "b", "c")
    assert result.truncated is False
    result = expand_dependencies(graph, seeds=("a",), max_hops=5, max_candidates=2)
    assert result.truncated is True
    assert len(result.visited) == 2
    result = expand_dependencies(graph, seeds=("missing",), max_hops=1)
    assert result.unresolved == ("missing",)
    result = expand_dependencies({"a": ("ghost",)}, seeds=("a",), max_hops=1)
    assert result.unresolved == ("ghost",)
