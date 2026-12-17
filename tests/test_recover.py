"""Recovery protocol: exact bytes, history, expiry, denial (ARCH §3.1)."""

import time

from terse.application import TerseService
from terse.core.information import content_digest, make_ref_id


def make_ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    return ws


def test_exact_range_recovery_non_utf8(tmp_path) -> None:
    ws = make_ws(tmp_path)
    data = b"\xff\xfeabc\x00def\x80"
    (ws / "raw.bin").write_bytes(data)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("raw.bin")
    assert ref is not None
    result = svc.recover(ref.ref_id, start=2, end=5)
    assert result.status == "ok"
    assert result.data == b"abc"
    assert result.encoding == "bytes"
    assert result.text is None


def test_range_ending_on_newline_covers_one_line(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.txt").write_text("a\nb\nc")
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.txt")
    assert ref is not None
    result = svc.recover(ref.ref_id, start=0, end=2)  # exact bytes "a\n"
    assert result.status == "ok"
    assert result.data == b"a\n"
    assert result.span is not None
    assert (result.span.line_start, result.span.line_end) == (1, 1)


def test_range_out_of_bounds_is_unavailable(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.txt").write_text("hello")
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.txt")
    assert ref is not None
    result = svc.recover(ref.ref_id, start=0, end=999)
    assert result.status == "unavailable"
    assert result.data is None


def test_changed_file_without_snapshot_is_stale_never_relabeled(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.py").write_text("def f():\n    return 1\n")
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    old_digest = ref.version_digest
    (ws / "a.py").write_text("def f():\n    return 2\n")
    result = svc.recover(ref.ref_id, expected_version=old_digest)
    assert result.status == "stale"
    assert result.data is None
    assert result.current_digest != old_digest
    # a fresh recovery returns the new bytes labeled with the new version
    fresh = svc.recover(ref.ref_id)
    assert fresh.status == "ok"
    assert fresh.version_digest == content_digest(b"def f():\n    return 2\n")
    assert fresh.data == b"def f():\n    return 2\n"


def test_historical_snapshot_recovery_after_edit_and_delete(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.py").write_text("def f():\n    return 1\n")
    svc = TerseService(ws, snapshot_blobs=True)
    svc.index()
    ref = svc.source_ref("a.py")
    assert ref is not None
    old_digest = ref.version_digest
    (ws / "a.py").write_text("def f():\n    return 2\n")
    svc.index()
    result = svc.recover(ref.ref_id, expected_version=old_digest)
    assert result.status == "ok"
    assert result.historical is True
    assert result.data == b"def f():\n    return 1\n"
    # even after deletion, the authorized retained snapshot is exact or reported
    (ws / "a.py").unlink()
    after_delete = svc.recover(ref.ref_id, expected_version=old_digest)
    assert after_delete.status == "ok"
    assert after_delete.data == b"def f():\n    return 1\n"


def test_expired_snapshot_reported_expired(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.txt").write_text("data")
    svc = TerseService(ws)
    svc.index()
    digest = svc.store.put_blob(b"old", ref_id="x", relpath="a.txt", expires_at=time.time() - 10)
    result = svc.recover(f"blob:{digest}")
    assert result.status == "expired"
    assert result.data is None


def test_cross_workspace_forged_ref_not_found(tmp_path) -> None:
    ws1 = make_ws(tmp_path)
    (ws1 / "a.py").write_text("def f():\n    return 1\n")
    ws2 = tmp_path / "ws2"
    ws2.mkdir()
    (ws2 / "a.py").write_text("def f():\n    return 1\n")
    s1, s2 = TerseService(ws1), TerseService(ws2)
    s1.index()
    s2.index()
    ref1 = s1.source_ref("a.py")
    assert ref1 is not None
    forged = s2.recover(ref1.ref_id)
    assert forged.status == "not_found"
    assert forged.data is None


def test_forged_secret_ref_never_returns_data(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / ".env").write_text("KEY=secret-value")
    svc = TerseService(ws)
    svc.index()
    forged_id = make_ref_id(svc.scope.workspace_id, ".env")
    result = svc.recover(forged_id)
    assert result.status == "not_found"
    assert result.data is None
    assert svc.source_ref(".env") is None


def test_tool_output_snapshot_blob_recovery(tmp_path) -> None:
    ws = make_ws(tmp_path)
    (ws / "a.py").write_text("def f():\n    return 1\n")
    svc = TerseService(ws)
    svc.index()
    digest = svc.store.put_blob(
        b"tool original",
        ref_id="tool-output",
        relpath="<tool-output>",
        expires_at=time.time() + 3600,
    )
    result = svc.recover(f"blob:{digest}")
    assert result.status == "ok"
    assert result.data == b"tool original"
    assert content_digest(b"tool original") == digest
