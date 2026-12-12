"""Typed information contracts and authorization policy (ARCH §3, §10)."""

from pathlib import Path

from terse.core.information import (
    AuthorizationPolicy,
    Decision,
    SourceRef,
    WorkspaceScope,
    authorization_policy_for,
    content_digest,
    make_ref_id,
)


def test_content_digest_is_sha256_of_exact_bytes() -> None:
    assert (
        content_digest(b"abc") == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
    )


def test_ref_id_deterministic_and_workspace_scoped() -> None:
    a = make_ref_id("ws-1", "src/x.py")
    assert a == make_ref_id("ws-1", "src/x.py")
    assert a != make_ref_id("ws-2", "src/x.py")
    assert a.startswith("src_")
    # opaque: raw path must not be recoverable from the ref text
    assert "src/x.py" not in a


def test_scope_from_root_is_stable(tmp_path) -> None:
    s1 = WorkspaceScope.from_root(tmp_path)
    s2 = WorkspaceScope.from_root(tmp_path.resolve())
    assert s1.workspace_id == s2.workspace_id
    assert s1.root == tmp_path.resolve()


def test_policy_allows_normal_in_root_path(tmp_path) -> None:
    policy: AuthorizationPolicy = authorization_policy_for(tmp_path)
    assert policy.decide_relpath("src/x.py") is Decision.ALLOW


def test_policy_denies_path_escape(tmp_path) -> None:
    policy = authorization_policy_for(tmp_path)
    assert policy.decide_relpath("../secret.txt") is Decision.DENY
    assert policy.decide_relpath("a/../../secret.txt") is Decision.DENY
    assert policy.decide_relpath("/etc/passwd") is Decision.DENY


def test_policy_denies_secrets_and_credentials(tmp_path) -> None:
    policy = authorization_policy_for(tmp_path)
    for name in (".env", "id_rsa", "server.pem", "credentials.json", "token.key"):
        assert policy.decide_relpath(name) is Decision.DENY, name


def test_policy_denies_vcs_internals(tmp_path) -> None:
    policy = authorization_policy_for(tmp_path)
    assert policy.decide_relpath(".git/config") is Decision.DENY


def test_policy_symlink_component_denied_when_flagged() -> None:
    policy = authorization_policy_for(Path("/ws"))
    assert policy.decide_relpath("link.txt", has_symlink_component=True) is Decision.DENY
    assert policy.decide_relpath("link.txt") is Decision.ALLOW
    relaxed = AuthorizationPolicy(root=Path("/ws"), allow_symlinks=True)
    assert relaxed.decide_relpath("link.txt", has_symlink_component=True) is Decision.ALLOW


def test_sourceref_carries_version_and_provenance() -> None:
    ref = SourceRef(
        ref_id="src_abc",
        workspace_id="ws-1",
        relpath="src/x.py",
        kind="code",
        version_digest=content_digest(b"x"),
        encoding="utf-8",
        trust="workspace",
    )
    assert ref.version_digest
    assert ref.recovery_status() == "available"
