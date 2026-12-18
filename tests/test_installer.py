"""Installer lifecycle: idempotent, conflict-safe, rollback (ARCH §9.1)."""

import json
from pathlib import Path

from terse.installer import install_harness, probe_harness, uninstall_harness

REPO = Path(__file__).resolve().parent.parent


def read_json(path: Path) -> dict:
    return json.loads(path.read_text())


def test_opencode_install_idempotent_and_matches_packaged_bridge(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    result = install_harness(ws, "opencode")
    assert result.conflicts == []
    dest = ws / ".opencode" / "plugins" / "terse" / "index.ts"
    assert dest.read_bytes() == (REPO / "bridges" / "opencode" / "index.ts").read_bytes()
    second = install_harness(ws, "opencode")
    assert second.changed == []


def test_opencode_dry_run_writes_nothing(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    result = install_harness(ws, "opencode", dry_run=True)
    assert result.changed
    assert not (ws / ".opencode").exists()
    assert not (ws / ".terse").exists()


def test_opencode_conflict_refuses_and_force_backs_up(tmp_path) -> None:
    ws = tmp_path / "ws"
    dest = ws / ".opencode" / "plugins" / "terse"
    dest.mkdir(parents=True)
    (dest / "index.ts").write_text("// user plugin\n")
    result = install_harness(ws, "opencode")
    assert result.conflicts
    assert (dest / "index.ts").read_text() == "// user plugin\n"
    forced = install_harness(ws, "opencode", force=True)
    assert forced.conflicts == []
    assert "execute.after" in (dest / "index.ts").read_text()
    backups = list((ws / ".terse" / "backups").glob("*.bak"))
    assert backups and backups[0].read_text() == "// user plugin\n"


def test_opencode_uninstall_refuses_user_tampered_file(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    install_harness(ws, "opencode")
    dest = ws / ".opencode" / "plugins" / "terse" / "index.ts"
    dest.write_text("// user edited after install\n")
    result = uninstall_harness(ws, "opencode")
    assert result.conflicts
    assert dest.exists()


def test_claude_install_preserves_unrelated_and_user_hook(tmp_path) -> None:
    ws = tmp_path / "ws"
    settings = ws / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    user_hook = {"matcher": "Bash", "hooks": [{"type": "command", "command": "echo user"}]}
    settings.write_text(json.dumps({"model": "m1", "hooks": {"PostToolUse": [user_hook]}}))
    result = install_harness(ws, "claude-code")
    assert result.conflicts == []
    config = read_json(settings)
    assert config["model"] == "m1"
    assert user_hook in config["hooks"]["PostToolUse"]
    assert len(config["hooks"]["PostToolUse"]) == 2
    again = install_harness(ws, "claude-code")
    assert again.changed == []


def test_claude_uninstall_preserves_later_user_edits(tmp_path) -> None:
    ws = tmp_path / "ws"
    settings = ws / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text(json.dumps({"model": "m1"}))
    install_harness(ws, "claude-code")
    config = read_json(settings)
    config["model"] = "m2-user-edit"
    config["custom"] = {"keep": True}
    settings.write_text(json.dumps(config))
    result = uninstall_harness(ws, "claude-code")
    assert result.conflicts == []
    after = read_json(settings)
    assert after["model"] == "m2-user-edit"
    assert after["custom"] == {"keep": True}
    assert "hooks" not in after or not after.get("hooks", {}).get("PostToolUse")


def test_claude_invalid_json_refused_untouched(tmp_path) -> None:
    ws = tmp_path / "ws"
    settings = ws / ".claude" / "settings.json"
    settings.parent.mkdir(parents=True)
    settings.write_text("{not json")
    result = install_harness(ws, "claude-code")
    assert result.conflicts
    assert settings.read_text() == "{not json"


def test_codex_install_never_uses_unsupported_replacement_fields(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    result = install_harness(ws, "codex")
    assert result.conflicts == []
    text = (ws / ".codex" / "hooks.json").read_text()
    assert "updatedMCPToolOutput" not in text
    assert "suppressOutput" not in text
    config = json.loads(text)
    assert "SessionStart" in config["hooks"]
    assert "PostToolUse" in config["hooks"]  # observe-only hook
    removed = uninstall_harness(ws, "codex")
    assert removed.conflicts == []
    assert not (ws / ".codex" / "hooks.json").exists()


def test_antigravity_install_preserves_other_hook_names(tmp_path) -> None:
    ws = tmp_path / "ws"
    hooks = ws / ".agents" / "hooks.json"
    hooks.parent.mkdir(parents=True)
    user_hooks = {"mine": {"Stop": [{"command": "./stop.sh"}]}}
    hooks.write_text(json.dumps(user_hooks))
    result = install_harness(ws, "antigravity")
    assert result.conflicts == []
    # User .agents/hooks.json is never modified; plugin is isolated in terse.
    assert read_json(hooks) == user_hooks
    plugin_root = ws / ".agents" / "plugins" / "terse"
    assert (plugin_root / "plugin.json").is_file()
    assert (plugin_root / "mcp_config.json").is_file()
    plugin_hooks = read_json(plugin_root / "hooks.json")
    assert "PreInvocation" in plugin_hooks["terse"]
    assert "PostToolUse" in plugin_hooks["terse"]
    removed = uninstall_harness(ws, "antigravity")
    assert removed.conflicts == []
    assert read_json(hooks) == user_hooks
    assert not plugin_root.exists()


def test_uninstall_when_not_installed(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    result = uninstall_harness(ws, "claude-code")
    assert result.conflicts


def test_doctor_probe_shape_for_all_harnesses() -> None:
    for harness in ("opencode", "claude-code", "codex", "antigravity"):
        info = probe_harness(harness)
        assert info["harness"] == harness
        assert info["capabilities"]
        for cap in info["capabilities"]:
            assert {"operation", "surface", "state"} <= set(cap)


def test_opencode_bridge_from_built_wheel(tmp_path) -> None:
    """The packaged bridge installs, upgrades, conflicts and uninstalls."""
    import os
    import subprocess
    import sys
    import zipfile

    wheel_dir = tmp_path / "dist"
    subprocess.run(
        ["uv", "build", "--wheel", "--out-dir", str(wheel_dir)],
        cwd=REPO,
        check=True,
        capture_output=True,
    )
    wheel = next(wheel_dir.glob("*.whl"))
    extracted = tmp_path / "wheel"
    with zipfile.ZipFile(wheel) as archive:
        archive.extractall(extracted)
    packaged = extracted / "terse" / "_bridges" / "opencode" / "index.ts"
    assert packaged.read_bytes() == (REPO / "bridges" / "opencode" / "index.ts").read_bytes()

    project = tmp_path / "project"
    project.mkdir()
    env = {**os.environ, "PYTHONPATH": str(extracted)}

    def terse(*args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-m", "terse", *args],
            cwd=project,
            env=env,
            capture_output=True,
            text=True,
        )

    bridge = project / ".opencode" / "plugins" / "terse" / "index.ts"
    first = terse("install", "--harness", "opencode", "--workspace", str(project), "--json")
    assert first.returncode == 0, first.stderr
    assert bridge.read_bytes() == packaged.read_bytes()

    upgrade = terse("install", "--harness", "opencode", "--workspace", str(project), "--json")
    assert upgrade.returncode == 0
    assert json.loads(upgrade.stdout)["changed"] == []

    bridge.write_text(bridge.read_text() + "// user edit\n")
    conflict = terse("install", "--harness", "opencode", "--workspace", str(project), "--json")
    assert conflict.returncode == 3
    assert "user edit" in bridge.read_text()

    forced = terse(
        "install", "--harness", "opencode", "--workspace", str(project), "--json", "--force"
    )
    assert forced.returncode == 0
    assert list((project / ".terse" / "backups").glob("*.bak"))

    removed = terse("uninstall", "--harness", "opencode", "--workspace", str(project), "--json")
    assert removed.returncode == 0
    assert not bridge.exists()


def test_opencode_install_preserves_plugin_options_and_unrelated_config(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    plugin_entry = {
        "package": ".opencode/plugins/terse",
        "options": {
            "enabled": True,
            "snapshotOriginal": True,
            "transport": "worker",
            "adaptiveRendering": True,
        },
    }
    config = {
        "$schema": "https://opencode.ai/config.json",
        "plugins": [plugin_entry],
        "theme": "user-theme",
    }
    target = ws / "opencode.json"
    target.write_text(json.dumps(config, indent=2) + "\n")

    assert install_harness(ws, "opencode", with_mcp=True).conflicts == []
    after_install = read_json(target)
    assert after_install["plugins"] == [plugin_entry]
    assert after_install["theme"] == "user-theme"
    assert after_install["mcp"]["terse"]["type"] == "local"

    # Upgrade is idempotent and never rewrites the user's manual options.
    install_harness(ws, "opencode", with_mcp=True)
    assert read_json(target)["plugins"] == [plugin_entry]
    assert list((ws / ".terse" / "backups").glob("*.bak"))

    uninstall_harness(ws, "opencode")
    assert read_json(target) == config
    # Backups stay available for rollback after uninstall.
    assert list((ws / ".terse" / "backups").glob("*.bak"))


def test_installed_hook_uses_the_running_interpreter(tmp_path) -> None:
    import sys

    ws = tmp_path / "ws"
    ws.mkdir()
    install_harness(ws, "claude-code")
    config = read_json(ws / ".claude" / "settings.json")
    command = config["hooks"]["PostToolUse"][0]["hooks"][0]["command"]
    assert command == sys.executable


def test_reinstall_recreates_a_missing_manifest(tmp_path) -> None:
    ws = tmp_path / "ws"
    ws.mkdir()
    install_harness(ws, "claude-code")
    manifest = ws / ".terse" / "install-manifest-claude-code.json"
    assert manifest.exists()
    manifest.unlink()
    again = install_harness(ws, "claude-code")
    assert again.changed == []
    assert manifest.exists()
