"""Unified information contracts and authorization policy.

Pure data and decisions only: no filesystem, storage, transport, or harness
imports, and no filesystem access. Authorization decisions are pure
functions of a workspace-relative path plus explicit symlink flags supplied
by the calling adapter; adapters re-check at access time.
"""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from enum import Enum
from pathlib import Path

SECRET_SUFFIXES = frozenset({".pem", ".key", ".p12", ".pfx", ".kdbx"})
SECRET_BASENAMES = frozenset(
    {
        "id_rsa",
        "id_ed25519",
        "id_ecdsa",
        "id_dsa",
        "credentials",
        "credentials.json",
        ".netrc",
        ".aws",
    }
)
DENIED_PARTS = frozenset({".git"})


def content_digest(data: bytes) -> str:
    """SHA-256 hex digest of exact bytes (version identity)."""
    return hashlib.sha256(data).hexdigest()


def make_workspace_id(root: Path) -> str:
    canonical = str(root.absolute())
    return "ws_" + hashlib.sha256(canonical.encode("utf-8")).hexdigest()[:24]


def make_ref_id(workspace_id: str, relpath: str) -> str:
    """Opaque workspace-scoped source identity; embeds no path."""
    digest = hashlib.sha256(f"{workspace_id}\0{relpath}".encode()).hexdigest()
    return "src_" + digest[:24]


def is_secret_relpath(relpath: str) -> bool:
    """True for credential material that is never indexed or recovered."""
    parts = [p for p in relpath.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts:
        return False
    for part in parts:
        low = part.lower()
        if low in DENIED_PARTS:
            return True
        if low in SECRET_BASENAMES:
            return True
        if low in (".envrc", "auth.json"):
            return True
        env_like = low == ".env" or low.startswith(".env.") or low.endswith(".env")
        if env_like and low != ".env.example":
            return True
        if "credential" in low and low.endswith((".json", ".txt", "")):
            return True
        if "secret" in low and low.endswith((".yaml", ".yml", ".json", ".txt", ".env")):
            return True
        if low.endswith(tuple(SECRET_SUFFIXES)) and not low.endswith(".pub"):
            return True
    return False


class Decision(Enum):
    ALLOW = "allow"
    DENY = "deny"


@dataclass(frozen=True)
class AuthorizationPolicy:
    """Explicit authorized roots and deny rules.

    Refs never grant access: every recovery re-evaluates `decide` against the
    current policy. Symlinks are denied by default at any component.
    """

    root: Path
    policy_version: int = 1
    allow_symlinks: bool = False

    def decide_relpath(self, relpath: str, *, has_symlink_component: bool = False) -> Decision:
        """Pure authorization decision for a workspace-relative path.

        The calling adapter supplies `has_symlink_component` from its own
        filesystem inspection; this core function performs no I/O.
        """
        if has_symlink_component and not self.allow_symlinks:
            return Decision.DENY
        normalized = relpath.replace("\\", "/")
        parts = [p for p in normalized.split("/") if p not in ("", ".")]
        if not parts or normalized.startswith("/"):
            return Decision.DENY
        if ".." in parts:
            return Decision.DENY
        if is_secret_relpath("/".join(parts)):
            return Decision.DENY
        return Decision.ALLOW


@dataclass(frozen=True)
class WorkspaceScope:
    workspace_id: str
    root: Path
    policy_version: int = 1

    @classmethod
    def from_root(cls, root: Path, policy_version: int = 1) -> WorkspaceScope:
        # `root` is expected to be an already-resolved absolute path passed by the adapter.
        absolute = root if root.is_absolute() else root.absolute()
        return cls(
            workspace_id=make_workspace_id(absolute),
            root=absolute,
            policy_version=policy_version,
        )


def authorization_policy_for(
    root: Path, policy_version: int = 1, allow_symlinks: bool = False
) -> AuthorizationPolicy:
    # Lexical only (no I/O); callers pass an already-canonical root.
    return AuthorizationPolicy(
        root=root.absolute(), policy_version=policy_version, allow_symlinks=allow_symlinks
    )


@dataclass(frozen=True)
class SourceRef:
    ref_id: str
    workspace_id: str
    relpath: str
    kind: str
    version_digest: str
    encoding: str
    trust: str = "workspace"

    def recovery_status(self) -> str:
        return "available" if self.version_digest else "unavailable"


@dataclass(frozen=True)
class SourceSpan:
    """Byte range [start, end) into the exact original bytes."""

    ref_id: str
    version_digest: str
    start: int
    end: int
    line_start: int
    line_end: int

    def __post_init__(self) -> None:
        if self.start < 0 or self.end < self.start:
            raise ValueError("invalid byte span")


@dataclass(frozen=True)
class SymbolRecord:
    symbol_id: str
    ref_id: str
    qualified_name: str
    kind: str
    span: SourceSpan
    language: str
    parser_version: str
    signature_span: SourceSpan | None = None


@dataclass(frozen=True)
class Relation:
    from_id: str
    to_name: str
    kind: str
    confidence: str
    provenance: str
    to_id: str | None = None
