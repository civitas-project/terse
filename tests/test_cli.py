"""Real subprocess CLI smoke (ARCH §8, M0 gate)."""

import base64
import json
import subprocess
import sys


def run_cli(*args: str, cwd=None):
    return subprocess.run(
        [sys.executable, "-m", "terse", *args],
        capture_output=True,
        text=True,
        timeout=60,
        cwd=cwd,
    )


def make_ws(tmp_path):
    ws = tmp_path / "ws"
    ws.mkdir()
    (ws / "a.py").write_text("def allocate(size):\n    return size\n" + "# pad\n" * 60)
    return ws


def test_help_and_version() -> None:
    help_run = run_cli("--help")
    assert help_run.returncode == 0
    assert "context" in help_run.stdout
    version_run = run_cli("--version")
    assert version_run.returncode == 0
    assert "terse" in version_run.stdout


def test_context_json_and_text_agree(tmp_path) -> None:
    ws = make_ws(tmp_path)
    as_json = run_cli("context", "--workspace", str(ws), "--query", "allocate", "--json")
    assert as_json.returncode == 0, as_json.stderr
    payload = json.loads(as_json.stdout)
    assert payload["version"] == 1
    assert payload["bundle"]["items"]
    assert "def allocate" in json.dumps(payload)
    as_text = run_cli("context", "--workspace", str(ws), "--query", "allocate")
    assert as_text.returncode == 0
    assert "terse-context v1" in as_text.stdout
    assert "def allocate" in as_text.stdout


def test_context_adaptive_text_is_smaller_and_json_unchanged(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    for i in range(40):
        (ws / f"pkg_module_{i:02d}.py").write_text(
            f"def shared_token_{i}():\n    return {i}\n" + "# shared_token pad\n" * 8
        )
    legacy = run_cli("context", "--workspace", str(ws), "--query", "shared_token")
    adaptive = run_cli(
        "context", "--workspace", str(ws), "--query", "shared_token", "--adaptive-rendering"
    )
    assert legacy.returncode == 0 and adaptive.returncode == 0
    assert adaptive.stdout != legacy.stdout
    assert len(adaptive.stdout.encode()) < len(legacy.stdout.encode())
    assert "items (" in adaptive.stdout
    refs = [
        line.split(" ref=")[1].split()[0] for line in legacy.stdout.splitlines() if " ref=" in line
    ]
    assert refs
    assert all(ref in adaptive.stdout for ref in refs)
    assert "def shared_token_0" in adaptive.stdout
    # JSON output is the structured surface: the flag never changes it.
    json_legacy = run_cli("context", "--workspace", str(ws), "--query", "shared_token", "--json")
    json_adaptive = run_cli(
        "context",
        "--workspace",
        str(ws),
        "--query",
        "shared_token",
        "--json",
        "--adaptive-rendering",
    )
    assert json_legacy.stdout == json_adaptive.stdout


def test_recover_text_and_json(tmp_path) -> None:
    ws = make_ws(tmp_path)
    status = json.loads(run_cli("status", "--workspace", str(ws), "--json").stdout or "{}")
    # status before index has no refs; index first
    run_cli("index", "--workspace", str(ws))
    status = json.loads(run_cli("status", "--workspace", str(ws), "--json").stdout)
    ref = status["refs"][0]
    text_run = run_cli("recover", "--workspace", str(ws), "--ref", ref)
    assert text_run.returncode == 0, text_run.stderr
    assert "def allocate" in text_run.stdout
    json_run = run_cli("recover", "--workspace", str(ws), "--ref", ref, "--json")
    assert json_run.returncode == 0
    payload = json.loads(json_run.stdout)
    assert payload["status"] == "ok"
    assert base64.b64decode(payload["content_b64"]) == (ws / "a.py").read_bytes()


def test_recover_forged_ref_exit_code(tmp_path) -> None:
    ws = make_ws(tmp_path)
    run = run_cli("recover", "--workspace", str(ws), "--ref", "src_forged000", "--json")
    assert run.returncode == 3
    assert json.loads(run.stdout)["status"] == "not_found"


def test_doctor_opencode_shape(tmp_path) -> None:
    run = run_cli("doctor", "--harness", "opencode", "--json")
    assert run.returncode == 0
    payload = json.loads(run.stdout)
    assert payload["harness"] == "opencode"
    assert any(c["operation"] == "replace_tool_result" for c in payload["capabilities"])


def test_checkpoint_save_restore_cli(tmp_path) -> None:
    ws = make_ws(tmp_path)
    save = run_cli(
        "checkpoint",
        "save",
        "--workspace",
        str(ws),
        "--task-id",
        "t1",
        "--objective",
        "fix allocate",
        "--pending",
        "run tests",
        "--next-step",
        "run tests",
        "--json",
    )
    assert save.returncode == 0, save.stderr
    restore = run_cli("checkpoint", "restore", "--workspace", str(ws), "--task-id", "t1", "--json")
    assert restore.returncode == 0
    assert json.loads(restore.stdout)["objective"] == "fix allocate"


def test_install_opencode_dry_run_then_real(tmp_path) -> None:
    ws = make_ws(tmp_path)
    dry = run_cli("install", "--harness", "opencode", "--workspace", str(ws), "--dry-run", "--json")
    assert dry.returncode == 0
    assert not (ws / ".opencode" / "plugins" / "terse" / "index.ts").exists()
    real = run_cli("install", "--harness", "opencode", "--workspace", str(ws), "--json")
    assert real.returncode == 0, real.stderr
    bridge = ws / ".opencode" / "plugins" / "terse" / "index.ts"
    assert bridge.exists()
    assert "execute.after" in bridge.read_text()
    again = run_cli("install", "--harness", "opencode", "--workspace", str(ws), "--json")
    assert json.loads(again.stdout)["changed"] == []
    removed = run_cli("uninstall", "--harness", "opencode", "--workspace", str(ws), "--json")
    assert removed.returncode == 0
    assert not bridge.exists()


def test_checkpoint_restore_text_matches_requested_task(tmp_path) -> None:
    ws = make_ws(tmp_path)
    first = run_cli(
        "checkpoint",
        "save",
        "--workspace",
        str(ws),
        "--task-id",
        "A",
        "--objective",
        "task-A-objective",
    )
    assert first.returncode == 0, first.stderr
    second = run_cli(
        "checkpoint",
        "save",
        "--workspace",
        str(ws),
        "--task-id",
        "B",
        "--objective",
        "task-B-objective",
    )
    assert second.returncode == 0, second.stderr
    restore = run_cli("checkpoint", "restore", "--workspace", str(ws), "--task-id", "A")
    assert restore.returncode == 0
    assert "task-A-objective" in restore.stdout
    assert "task-B-objective" not in restore.stdout


def test_stats_survives_malformed_record_fields(tmp_path) -> None:
    ws = make_ws(tmp_path)
    record = ws / ".terse" / "intercept.jsonl"
    record.parent.mkdir(parents=True, exist_ok=True)
    record.write_text(
        json.dumps({"request_bytes": "abc", "provider_usage": {"input_tokens": "x"}})
        + "\n"
        + json.dumps({"request_bytes": 10, "original_request_bytes": 20})
        + "\n"
    )
    run = run_cli("stats", "--workspace", str(ws), "--json")
    assert run.returncode == 0, run.stderr
    payload = json.loads(run.stdout)
    assert payload["requests"] == 2
    assert payload["request_bytes"] == 10


def test_read_stdin_json_survives_invalid_utf8(monkeypatch) -> None:
    import io

    from terse.cli import _read_stdin_json

    fake = io.TextIOWrapper(io.BytesIO(b'\xff\xfe{"x": 1}'), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", fake)
    assert _read_stdin_json() == {}


def test_read_stdin_json_uses_binary_buffer(monkeypatch) -> None:
    import io

    from terse.cli import _read_stdin_json

    fake = io.TextIOWrapper(io.BytesIO(b'{"a": 1}'), encoding="utf-8")
    monkeypatch.setattr("sys.stdin", fake)
    assert _read_stdin_json() == {"a": 1}
