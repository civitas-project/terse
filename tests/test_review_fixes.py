"""Regression tests for the independent final review findings."""

import base64
import json
import time

import pytest

from terse.application import TerseService
from terse.core.context import Fidelity
from terse.core.information import content_digest, is_secret_relpath
from terse.core.optimization import ExecutionEvidence, transform_tool_output
from terse.installer import install_harness, uninstall_harness
from terse.storage import CorruptStoreError, WorkspaceStore

PYTEST_NO_SUMMARY = (
    "tests/test_pad.py .....\n" * 40
    + """FAILED tests/test_a.py::test_alloc - assert 112 == 128
E       assert 112 == 128
"""
)


def make_ws(tmp_path, files: dict[str, str] | None = None):
    ws = tmp_path / "ws"
    ws.mkdir(exist_ok=True)
    for rel, content in (files or {"a.py": "def f():\n    return 1\n"}).items():
        path = ws / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)
    return ws


# --- Critical 1: symlink state/installer escape -------------------------------


def test_purge_all_refuses_symlinked_state_dir(tmp_path) -> None:
    ws = make_ws(tmp_path)
    victim = tmp_path / "victim"
    victim.mkdir()
    (victim / "keep.txt").write_text("keep")
    (ws / ".terse").symlink_to(victim, target_is_directory=True)
    svc = TerseService(ws)
    with pytest.raises(CorruptStoreError):
        svc.purge_all()
    assert (victim / "keep.txt").read_text() == "keep"


def test_put_blob_refuses_symlinked_blobs_dir(tmp_path) -> None:
    ws = make_ws(tmp_path)
    store = WorkspaceStore(ws)
    outside = tmp_path / "blob-victim"
    outside.mkdir()
    store.blobs_dir.parent.mkdir(parents=True, exist_ok=True)
    store.blobs_dir.symlink_to(outside, target_is_directory=True)
    with pytest.raises(CorruptStoreError):
        store.put_blob(b"x", ref_id="r", relpath="a.py", expires_at=time.time() + 60)
    assert list(outside.iterdir()) == []


def test_installer_refuses_symlinked_opencode_dir(tmp_path) -> None:
    ws = make_ws(tmp_path)
    outside = tmp_path / "outside-plugins"
    outside.mkdir()
    (ws / ".opencode").symlink_to(outside, target_is_directory=True)
    result = install_harness(ws, "opencode")
    assert result.conflicts
    assert list(outside.iterdir()) == []


def test_discovery_swap_to_symlink_before_read_never_reads_target(tmp_path) -> None:
    from terse.core.information import authorization_policy_for
    from terse.discovery import discover

    ws = make_ws(tmp_path, {"a.txt": "public"})
    secret = tmp_path / "secret.txt"
    secret.write_text("SWAPPED_SECRET")

    def swap(paths):
        (ws / "a.txt").unlink()
        (ws / "a.txt").symlink_to(secret)

    result = discover(ws, authorization_policy_for(ws), _after_listing=swap)
    assert all(f.data != b"SWAPPED_SECRET" for f in result.files)


# --- Important 1: blob re-authorization, sensitive-before-snapshot ------------


def test_orphan_blob_without_db_row_never_served(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    store = svc.store
    # place a blob file with no DB row (orphan)
    digest = content_digest(b"orphan-data")
    path = store.blob_path(digest)
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"orphan-data")
    result = svc.recover(f"blob:{digest}")
    assert result.status in ("unavailable", "expired")
    assert result.data is None


def test_secret_blob_relpath_denied_on_recovery(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    digest = svc.store.put_blob(
        b"secret-bytes", ref_id="src_x", relpath=".env", expires_at=time.time() + 3600
    )
    result = svc.recover(f"blob:{digest}")
    assert result.status == "denied"
    assert result.data is None


def test_tool_output_sensitive_never_snapshotted(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    secret = "-----BEGIN PRIVATE KEY-----\nMIIB\n" * 40
    result = svc.filter_tool_output(
        {
            "tool": "bash",
            "output": secret,
            "status": "failure",
            "exit_code": 1,
            "snapshot_original": True,
        }
    )
    assert result["action"] == "pass"
    assert result["recover_ref"] is None
    assert svc.store.list_blobs() == []


# --- Important 2: stale relations after republish ------------------------------


def test_republish_drops_stale_relations(tmp_path) -> None:
    ws = make_ws(
        tmp_path,
        {
            "a.py": "def a():\n    return helper()\n",
            "b.py": "def helper():\n    return 1\n",
        },
    )
    svc = TerseService(ws)
    svc.index()
    _, _, _, relations1 = svc.store.load_snapshot()
    assert relations1
    (ws / "a.py").write_text("def a():\n    return 1\n")
    svc.index()
    _, _, _, relations2 = svc.store.load_snapshot()
    from_ids = {r.from_id for r in relations2}
    a_rel = [r for r in relations2 if r.to_name == "helper"]
    assert a_rel == [] or all(r.from_id not in from_ids or r.to_name != "helper" for r in a_rel)
    # context must not report the removed call as a live dependency
    bundle = svc.build_context(anchors=("a",))
    assert not any("helper" in u and "unresolved-call" in u for u in bundle.unknown)


# --- Important 3: filter fabrication -------------------------------------------


def test_pytest_without_summary_never_fabricates_pass_count() -> None:
    ev = ExecutionEvidence(tool="bash", output=PYTEST_NO_SUMMARY, exit_code=1)
    result = transform_tool_output(ev, recoverable=True)
    assert result.action == "transform"
    assert "0 passed" not in result.output
    assert "test_alloc" in result.output


def test_compiler_notes_preserved() -> None:
    output = ("note: building module with -O2\n" * 60) + (
        "src/a.c:10:5: error: expected ';'\nnote: expanded from macro\n"
    )
    ev = ExecutionEvidence(tool="bash", output=output, exit_code=1)
    result = transform_tool_output(ev, recoverable=True)
    assert result.action == "transform"
    assert "expanded from macro" in result.output


def test_git_filter_never_longer_than_original() -> None:
    lines = "\n".join(f" M file{i}.py" for i in range(80))
    ev = ExecutionEvidence(tool="bash", output=lines, exit_code=0)
    result = transform_tool_output(ev, recoverable=True)
    if result.action == "transform":
        assert len(result.output) < len(lines)


# --- Important 4/5/6: context bytes, unknown truncation, CLI exit --------------


def test_non_utf8_context_body_is_exact_base64(tmp_path) -> None:
    ws = make_ws(tmp_path)
    data = b"\xff\xfeabc\x00def"
    (ws / "raw.bin").write_bytes(data)
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("raw.bin")
    assert ref is not None
    bundle = svc.build_context(anchors=(ref.ref_id,), fidelity=Fidelity.L4)
    assert bundle.items
    item = bundle.items[0]
    assert item.encoding == "bytes-base64"
    assert base64.b64decode(item.body) == data


def test_unknown_coverage_truncation_is_marked(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    anchors = tuple(f"missing_{i}" for i in range(150))
    bundle = svc.build_context(anchors=anchors)
    assert any("unknown-truncated" in u for u in bundle.unknown)


def test_cli_context_blocked_exit_code(tmp_path) -> None:
    import subprocess
    import sys

    ws = make_ws(tmp_path)
    run = subprocess.run(
        [
            sys.executable,
            "-m",
            "terse",
            "context",
            "--workspace",
            str(ws),
            "--anchor",
            "no_such_thing",
        ],
        capture_output=True,
        text=True,
        timeout=60,
    )
    assert run.returncode == 2


# --- Important 7: installer ownership -------------------------------------------


def test_json_uninstall_modified_entry_conflicts_and_keeps_manifest(tmp_path) -> None:
    ws = make_ws(tmp_path)
    install_harness(ws, "claude-code")
    settings = ws / ".claude" / "settings.json"
    config = json.loads(settings.read_text())
    # user edits the Terse-owned hook command
    config["hooks"]["PostToolUse"][0]["hooks"][0]["command"] = "echo user-changed"
    settings.write_text(json.dumps(config))
    result = uninstall_harness(ws, "claude-code")
    assert result.conflicts
    assert (ws / ".terse" / "install-manifest-claude-code.json").exists()
    after = json.loads(settings.read_text())
    assert after["hooks"]["PostToolUse"][0]["hooks"][0]["command"] == "echo user-changed"


def test_antigravity_install_refuses_unowned_terse_key(tmp_path) -> None:
    ws = make_ws(tmp_path)
    plugin_json = ws / ".agents" / "plugins" / "terse" / "plugin.json"
    plugin_json.parent.mkdir(parents=True)
    user_manifest = {"name": "custom-user-plugin"}
    plugin_json.write_text(json.dumps(user_manifest))
    result = install_harness(ws, "antigravity")
    assert result.conflicts
    assert json.loads(plugin_json.read_text()) == user_manifest


# --- Minor/security-adjacent ------------------------------------------------------


def test_expanded_secret_names() -> None:
    for name in (".envrc", "auth.json", "prod.env", "secrets.yaml", "secret-token.txt"):
        assert is_secret_relpath(name), name
    assert not is_secret_relpath("src/public.py")


def test_nested_call_attributed_to_inner_symbol() -> None:
    from terse.parsers import parse_file

    data = b"def outer():\n    def inner():\n        return target()\n    return inner()\n"
    result = parse_file(relpath="x.py", ref_id="src_x", version_digest="d" * 64, data=data)
    inner_calls = [r for r in result.relations if r.kind == "call" and r.to_name == "target"]
    outer_calls = [r for r in inner_calls if ":outer:" in r.from_id]
    assert outer_calls == []
    assert inner_calls


def test_recover_range_reports_real_line_numbers(tmp_path) -> None:
    ws = make_ws(tmp_path, {"a.txt": "one\ntwo\nthree\n"})
    svc = TerseService(ws)
    svc.index()
    ref = svc.source_ref("a.txt")
    assert ref is not None
    result = svc.recover(ref.ref_id, start=4, end=7)
    assert result.status == "ok"
    assert result.data == b"two"
    assert result.span is not None
    assert result.span.line_start == 2
