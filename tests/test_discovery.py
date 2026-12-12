"""Scoped discovery: ignore, symlink, size, special files (ARCH §4)."""

import os

import pytest

from terse.core.information import authorization_policy_for
from terse.discovery import UnstableFileError, discover, read_stable_bytes


def run_discover(root):
    return discover(root, authorization_policy_for(root))


def relpaths(result):
    return [f.relpath for f in result.files]


def test_walks_sorted_regular_files(tmp_path) -> None:
    (tmp_path / "b.py").write_text("b = 1\n")
    (tmp_path / "a").mkdir()
    (tmp_path / "a" / "x.txt").write_text("x")
    result = run_discover(tmp_path)
    assert relpaths(result) == ["a/x.txt", "b.py"]


def test_gitignore_patterns_and_negation(tmp_path) -> None:
    (tmp_path / ".gitignore").write_text("*.log\nbuild/\n!keep.log\n")
    (tmp_path / "a.log").write_text("a")
    (tmp_path / "keep.log").write_text("k")
    (tmp_path / "build").mkdir()
    (tmp_path / "build" / "out.py").write_text("x")
    (tmp_path / "main.py").write_text("x")
    result = run_discover(tmp_path)
    assert relpaths(result) == [".gitignore", "keep.log", "main.py"]


def test_malformed_ignore_pattern_is_explicit_diagnostic(tmp_path) -> None:
    (tmp_path / ".gitignore").write_text("[unclosed\n")
    (tmp_path / "a.py").write_text("x")
    result = run_discover(tmp_path)
    assert "a.py" in relpaths(result)
    assert any("malformed" in d for d in result.diagnostics)


def test_symlink_file_and_dir_never_followed(tmp_path) -> None:
    outside = tmp_path.parent / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_text("secret")
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "real.txt").write_text("real")
    (ws / "link.txt").symlink_to(outside / "secret.txt")
    (ws / "linkdir").symlink_to(outside, target_is_directory=True)
    result = run_discover(ws)
    assert relpaths(result) == ["real.txt"]
    skipped = {s.relpath: s.reason for s in result.skipped}
    assert skipped.get("link.txt") == "symlink"
    assert skipped.get("linkdir") == "symlink"


def test_secret_files_denied_never_discovered(tmp_path) -> None:
    (tmp_path / ".env").write_text("KEY=x")
    (tmp_path / "id_rsa").write_text("key")
    (tmp_path / "ok.py").write_text("x")
    result = run_discover(tmp_path)
    assert relpaths(result) == ["ok.py"]


def test_oversized_file_skipped_with_reason(tmp_path) -> None:
    (tmp_path / "big.bin").write_bytes(b"x" * 2048)
    result = discover(tmp_path, authorization_policy_for(tmp_path), max_file_bytes=1024)
    assert relpaths(result) == []
    assert {s.relpath: s.reason for s in result.skipped}["big.bin"] == "too-large"


def test_special_file_skipped(tmp_path) -> None:
    (tmp_path / "ok.txt").write_text("ok")
    os.mkfifo(tmp_path / "pipe")
    result = run_discover(tmp_path)
    assert relpaths(result) == ["ok.txt"]
    assert {s.relpath: s.reason for s in result.skipped}["pipe"] == "special"


def test_non_utf8_file_indexed_as_bytes(tmp_path) -> None:
    (tmp_path / "raw.bin").write_bytes(b"\xff\xfe\x00abc")
    result = run_discover(tmp_path)
    assert result.files[0].encoding == "bytes"
    assert len(result.files[0].digest) == 64


def test_deleted_between_listing_and_read_is_explicit(tmp_path) -> None:
    target = tmp_path / "gone.txt"
    target.write_text("x")
    result = discover(
        tmp_path,
        authorization_policy_for(tmp_path),
        _after_listing=lambda paths: target.unlink(),
    )
    assert relpaths(result) == []
    assert {s.relpath: s.reason for s in result.skipped}["gone.txt"] == "unreadable"


def test_read_stable_retries_on_concurrent_modification(tmp_path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("v1-content")
    state = {"calls": 0}

    def mutate_once():
        state["calls"] += 1
        if state["calls"] == 1:
            target.write_text("v2-content-longer")

    data = read_stable_bytes(target, _after_read=mutate_once)
    assert data == b"v2-content-longer"


def test_read_stable_raises_when_always_changing(tmp_path) -> None:
    target = tmp_path / "f.txt"
    target.write_text("v1")
    counter = {"n": 0}

    def mutate_always():
        counter["n"] += 1
        target.write_text(f"v{counter['n']}-{'x' * counter['n']}")

    with pytest.raises(UnstableFileError):
        read_stable_bytes(target, _after_read=mutate_always)
