"""Authorized scoped discovery for indexing and workspace maps.

Deterministic traversal respecting ignore rules, size limits, and symlink /
special-file policy. `.gitignore` is a convenience filter, never a security
policy: authorization (`AuthorizationPolicy`) is consulted separately and a
denied path is never read. Stable reads return bytes whose identity was
verified before and after reading; concurrent modification retries boundedly.
"""

from __future__ import annotations

import fnmatch
import os
import stat
from collections.abc import Callable
from dataclasses import dataclass
from pathlib import Path

from terse.core.information import AuthorizationPolicy, Decision, content_digest

DEFAULT_EXCLUDED_DIRS = frozenset(
    {
        ".git",
        ".terse",
        ".hypothesis",
        ".mypy_cache",
        ".next",
        ".nox",
        ".nuxt",
        ".opencode",
        ".pytest_cache",
        ".ruff_cache",
        ".tox",
        ".venv",
        "__pycache__",
        "build",
        "coverage",
        "dist",
        "node_modules",
        "target",
        "vendor",
        "venv",
    }
)

DEFAULT_MAX_FILE_BYTES = 1_048_576
DEFAULT_MAX_FILES = 10_000
DEFAULT_MAX_TOTAL_BYTES = 64 * 1024 * 1024


class UnstableFileError(OSError):
    """File kept changing across bounded stable-read attempts."""


class FileTooLargeError(OSError):
    """Contained read exceeded the caller's byte cap."""


@dataclass(frozen=True)
class KnownStat:
    """Prior identity for a relpath; stat-identical files skip re-reading."""

    key: tuple[int, int, int, int]  # ino, size, mtime_ns, ctime_ns
    digest: str
    encoding: str


@dataclass(frozen=True)
class DiscoveredFile:
    relpath: str
    path: Path
    size: int
    digest: str
    encoding: str  # utf-8 | bytes
    data: bytes  # b"" when stat_reused (input bytes unchanged; see KnownStat)
    stat_key: tuple[int, int, int, int] | None = None
    stat_reused: bool = False


@dataclass(frozen=True)
class Skipped:
    relpath: str
    # denied | symlink | special | too-large | unreadable | unstable |
    # default-excluded | limit
    reason: str


@dataclass(frozen=True)
class DiscoveryResult:
    files: tuple[DiscoveredFile, ...] = ()
    skipped: tuple[Skipped, ...] = ()
    diagnostics: tuple[str, ...] = ()
    # False when enumeration was incomplete (limits, unreadable entries,
    # unstable files): callers must not treat missing files as deletions.
    complete: bool = True


def _stat_key(path: Path) -> tuple[int, int, int]:
    st = path.stat()
    return (st.st_ino, st.st_size, st.st_mtime_ns)


def _read_once_nofollow(path: Path) -> tuple[bytes, tuple[int, int, int]]:
    """Open without following a final-component symlink; return (bytes, key)."""
    # O_NONBLOCK: a FIFO swapped in for a regular file must not block the open
    # forever; fstat below rejects it as non-regular.
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    fd = os.open(path, flags)
    try:
        st = os.fstat(fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {path}")
        with os.fdopen(fd, "rb") as handle:
            fd = -1
            data = handle.read()
        return data, (st.st_ino, st.st_size, st.st_mtime_ns)
    finally:
        if fd >= 0:
            os.close(fd)


def read_stable_bytes(path: Path, *, _after_read: Callable[[], None] | None = None) -> bytes:
    """Read bytes and verify identity around the read; retry on change.

    The final component is opened with O_NOFOLLOW where available, and the
    opened file's identity must match the path identity before and after the
    read (guards swap-to-symlink between listing and reading).
    """
    attempts = 4
    for _ in range(attempts):
        before = _stat_key(path)
        data, opened_key = _read_once_nofollow(path)
        if _after_read is not None:
            _after_read()
        after = _stat_key(path)
        if before == after == opened_key:
            return data
    raise UnstableFileError(f"file kept changing during read: {path}")


def _stat_key4(st: os.stat_result) -> tuple[int, int, int, int]:
    return (st.st_ino, st.st_size, st.st_mtime_ns, st.st_ctime_ns)


def _contained_components(relpath: str) -> list[str]:
    parts = [p for p in relpath.replace("\\", "/").split("/") if p not in ("", ".")]
    if not parts or ".." in parts:
        raise ValueError(f"unsafe relpath: {relpath!r}")
    return parts


def _open_contained(root: Path, relpath: str) -> tuple[int, int]:
    """Open (parent_fd, file_fd) for relpath under root, O_NOFOLLOW per component.

    Directory-fd-relative opens make parent-component symlink swaps fail
    with ELOOP at open time instead of silently following the link; there
    is no check-then-open window on intermediate components.
    """
    parts = _contained_components(relpath)
    flags_dir = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
    fd = os.open(root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        for part in parts[:-1]:
            next_fd = os.open(part, flags_dir, dir_fd=fd)
            os.close(fd)
            fd = next_fd
        file_fd = os.open(
            parts[-1],
            os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0),
            dir_fd=fd,
        )
    except BaseException:
        os.close(fd)
        raise
    return fd, file_fd


def stat_contained(root: Path, relpath: str) -> tuple[int, int, int, int]:
    """Identity key (ino, size, mtime_ns, ctime_ns) without reading bytes."""
    parent_fd, file_fd = _open_contained(root, relpath)
    try:
        st = os.fstat(file_fd)
        if not stat.S_ISREG(st.st_mode):
            raise OSError(f"not a regular file: {relpath}")
        return _stat_key4(st)
    finally:
        os.close(file_fd)
        os.close(parent_fd)


def read_contained_bytes(
    root: Path, relpath: str, *, max_bytes: int | None = None
) -> tuple[bytes, tuple[int, int, int, int]]:
    """Stable contained read; identity verified around the read (retry x4).

    Raises FileTooLargeError past `max_bytes`, UnstableFileError after
    bounded retries, and OSError (incl. ELOOP on symlink components)
    otherwise. Callers must treat failures as no-bytes, never fall back to
    an uncontained read.
    """
    parts = _contained_components(relpath)
    for _ in range(4):
        parent_fd, file_fd = _open_contained(root, relpath)
        try:
            st = os.fstat(file_fd)
            if not stat.S_ISREG(st.st_mode):
                raise OSError(f"not a regular file: {relpath}")
            before = _stat_key4(st)
            chunks: list[bytes] = []
            total = 0
            while True:
                chunk = os.read(file_fd, 65_536)
                if not chunk:
                    break
                total += len(chunk)
                if max_bytes is not None and total > max_bytes:
                    raise FileTooLargeError(relpath)
                chunks.append(chunk)
            after = _stat_key4(os.stat(parts[-1], dir_fd=parent_fd, follow_symlinks=False))
            if after == before and total == before[1]:
                return b"".join(chunks), before
        finally:
            os.close(file_fd)
            os.close(parent_fd)
    raise UnstableFileError(f"file kept changing during read: {relpath}")


@dataclass(frozen=True)
class _IgnorePattern:
    base: str  # posix relpath of containing dir, "" for root
    pattern: str
    negated: bool
    dir_only: bool
    anchored: bool

    def matches(self, relpath: str, is_dir: bool) -> bool:
        if self.dir_only and not is_dir:
            return False
        if self.base:
            if not (relpath == self.base or relpath.startswith(self.base + "/")):
                return False
            rel = relpath[len(self.base) + 1 :] if relpath != self.base else ""
            if not rel:
                return False
        else:
            rel = relpath
        pat = self.pattern
        if self.anchored or "/" in pat:
            return fnmatch.fnmatchcase(rel, pat) or fnmatch.fnmatchcase(rel, pat + "/*")
        basename = rel.rsplit("/", 1)[-1]
        return fnmatch.fnmatchcase(basename, pat) or any(
            fnmatch.fnmatchcase(part, pat) for part in rel.split("/")
        )


def _parse_ignore_text(
    text: str, base: str, diagnostics: list[str], label: str
) -> list[_IgnorePattern]:
    patterns: list[_IgnorePattern] = []
    for raw in text.splitlines():
        line = raw.rstrip()
        if not line or line.startswith("#"):
            continue
        negated = line.startswith("!")
        if negated or line.startswith("\\!") or line.startswith("\\#"):
            line = line[1:]
        if line.count("[") != line.count("]"):
            diagnostics.append(f"malformed ignore pattern in {label}: {raw!r}")
            continue
        dir_only = line.endswith("/")
        pat = line.rstrip("/")
        anchored = pat.startswith("/")
        pat = pat.lstrip("/")
        if not pat:
            continue
        patterns.append(
            _IgnorePattern(
                base=base, pattern=pat, negated=negated, dir_only=dir_only, anchored=anchored
            )
        )
    return patterns


def _is_ignored(patterns: list[_IgnorePattern], relpath: str, is_dir: bool) -> bool:
    decision = False
    for pattern in patterns:
        if pattern.matches(relpath, is_dir):
            decision = not pattern.negated
    return decision


def detect_encoding(data: bytes) -> str:
    try:
        data.decode("utf-8")
    except UnicodeDecodeError:
        return "bytes"
    return "utf-8"


def discover(
    root: Path,
    policy: AuthorizationPolicy,
    *,
    max_file_bytes: int = DEFAULT_MAX_FILE_BYTES,
    max_files: int = DEFAULT_MAX_FILES,
    max_total_bytes: int = DEFAULT_MAX_TOTAL_BYTES,
    known: dict[str, KnownStat] | None = None,
    _after_listing: Callable[[list[Path]], None] | None = None,
) -> DiscoveryResult:
    """List authorized regular files under `root` with stable byte snapshots.

    Traversal is directory-fd based: entries are statted and opened relative
    to an already-open parent directory with O_NOFOLLOW, so a symlinked
    component planted after listing cannot redirect reads outside `root`.
    `known` maps relpath -> prior (stat key, digest, encoding); a candidate
    whose contained stat key still matches is returned without re-reading
    its bytes (A10). `complete` is False whenever enumeration was partial.
    """
    resolved_root = root.resolve()
    skipped: list[Skipped] = []
    diagnostics: list[str] = []
    candidates: list[tuple[str, tuple[int, int, int, int]]] = []
    incomplete = False

    def load_ignore(
        dir_fd: int, rel_dir: str, patterns: list[_IgnorePattern]
    ) -> list[_IgnorePattern]:
        nonlocal incomplete
        target = ".gitignore" if not rel_dir else f"{rel_dir}/.gitignore"
        try:
            st = os.stat(".gitignore", dir_fd=dir_fd, follow_symlinks=False)
        except OSError:
            return patterns
        if not stat.S_ISREG(st.st_mode):
            return patterns  # symlink/special ignore file: never followed
        try:
            data, _key = read_contained_bytes(resolved_root, target, max_bytes=1_000_000)
        except OSError:
            diagnostics.append(f"unreadable ignore file: {target}")
            incomplete = True
            return patterns
        text = data.decode("utf-8", errors="replace")
        return patterns + _parse_ignore_text(text, rel_dir, diagnostics, target)

    def walk(dir_fd: int, rel_dir: str, patterns: list[_IgnorePattern]) -> None:
        nonlocal incomplete
        local_patterns = load_ignore(dir_fd, rel_dir, patterns)
        try:
            names = sorted(os.listdir(dir_fd))
        except OSError as exc:
            diagnostics.append(f"unreadable directory {rel_dir or '.'}: {exc}")
            incomplete = True
            return
        for name in names:
            relpath = name if not rel_dir else f"{rel_dir}/{name}"
            try:
                st = os.stat(name, dir_fd=dir_fd, follow_symlinks=False)
            except OSError:
                skipped.append(Skipped(relpath=relpath, reason="unreadable"))
                incomplete = True
                continue
            if stat.S_ISLNK(st.st_mode):
                skipped.append(Skipped(relpath=relpath, reason="symlink"))
                continue
            if stat.S_ISDIR(st.st_mode):
                if name in DEFAULT_EXCLUDED_DIRS:
                    skipped.append(Skipped(relpath=relpath, reason="default-excluded"))
                    continue
                if _is_ignored(local_patterns, relpath, is_dir=True):
                    continue
                flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_DIRECTORY", 0)
                try:
                    child_fd = os.open(name, flags, dir_fd=dir_fd)
                except OSError:
                    diagnostics.append(f"unreadable directory {relpath}")
                    incomplete = True
                    continue
                try:
                    walk(child_fd, relpath, local_patterns)
                finally:
                    os.close(child_fd)
                continue
            if not stat.S_ISREG(st.st_mode):
                skipped.append(Skipped(relpath=relpath, reason="special"))
                continue
            if _is_ignored(local_patterns, relpath, is_dir=False):
                continue
            candidates.append((relpath, _stat_key4(st)))

    root_fd = os.open(resolved_root, os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
    try:
        walk(root_fd, "", [])
    finally:
        os.close(root_fd)
    if _after_listing is not None:
        _after_listing([resolved_root / rel for rel, _ in candidates])

    files: list[DiscoveredFile] = []
    total_bytes = 0
    known = known or {}
    for relpath, listed_key in candidates:
        if len(files) >= max_files:
            skipped.append(Skipped(relpath=relpath, reason="limit"))
            diagnostics.append(f"max_files={max_files} reached; further files skipped")
            incomplete = True
            break
        if policy.decide_relpath(relpath) is not Decision.ALLOW:
            skipped.append(Skipped(relpath=relpath, reason="denied"))
            continue
        prior = known.get(relpath)
        if prior is not None:
            try:
                key_now = stat_contained(resolved_root, relpath)
            except OSError:
                skipped.append(Skipped(relpath=relpath, reason="unreadable"))
                incomplete = True
                continue
            if key_now == prior.key:
                if key_now[1] > max_file_bytes:
                    skipped.append(Skipped(relpath=relpath, reason="too-large"))
                    continue
                if total_bytes + key_now[1] > max_total_bytes:
                    skipped.append(Skipped(relpath=relpath, reason="limit"))
                    diagnostics.append(f"max_total_bytes={max_total_bytes} reached at {relpath}")
                    incomplete = True
                    break
                total_bytes += key_now[1]
                files.append(
                    DiscoveredFile(
                        relpath=relpath,
                        path=resolved_root / relpath,
                        size=key_now[1],
                        digest=prior.digest,
                        encoding=prior.encoding,
                        data=b"",
                        stat_key=key_now,
                        stat_reused=True,
                    )
                )
                continue
        if listed_key[1] > max_file_bytes:
            skipped.append(Skipped(relpath=relpath, reason="too-large"))
            continue
        if total_bytes + listed_key[1] > max_total_bytes:
            skipped.append(Skipped(relpath=relpath, reason="limit"))
            diagnostics.append(f"max_total_bytes={max_total_bytes} reached at {relpath}")
            incomplete = True
            break
        try:
            data, key_read = read_contained_bytes(resolved_root, relpath, max_bytes=max_file_bytes)
        except FileTooLargeError:
            skipped.append(Skipped(relpath=relpath, reason="too-large"))
            continue
        except UnstableFileError:
            skipped.append(Skipped(relpath=relpath, reason="unstable"))
            incomplete = True
            continue
        except OSError:
            skipped.append(Skipped(relpath=relpath, reason="unreadable"))
            incomplete = True
            continue
        if total_bytes + len(data) > max_total_bytes:
            # The file grew between listing and the stable read.
            skipped.append(Skipped(relpath=relpath, reason="limit"))
            diagnostics.append(f"max_total_bytes={max_total_bytes} reached at {relpath}")
            incomplete = True
            break
        total_bytes += len(data)
        files.append(
            DiscoveredFile(
                relpath=relpath,
                path=resolved_root / relpath,
                size=len(data),
                digest=content_digest(data),
                encoding=detect_encoding(data),
                data=data,
                stat_key=key_read,
            )
        )
    files.sort(key=lambda f: f.relpath)
    skipped.sort(key=lambda s: s.relpath)
    return DiscoveryResult(
        files=tuple(files),
        skipped=tuple(skipped),
        diagnostics=tuple(diagnostics),
        complete=not incomplete,
    )
