"""Runtime integration smoke tests executed inside the bubblewrap sandbox.

These probes run real commands and real Terse operations; mocked command
construction is not counted as runtime integration. They require the installed
harness and bubblewrap and are skipped where those are unavailable.
"""

from __future__ import annotations

import importlib.util
import json
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parent.parent

_spec = importlib.util.spec_from_file_location(
    "eval_paired_runtime", REPO / "benchmarks" / "eval_paired.py"
)
assert _spec is not None and _spec.loader is not None
ev = importlib.util.module_from_spec(_spec)
sys.modules[_spec.name] = ev
_spec.loader.exec_module(ev)

OPENCODE = shutil.which("opencode")
BWRAP = shutil.which("bwrap")

pytestmark = pytest.mark.skipif(
    BWRAP is None or OPENCODE is None,
    reason="bubblewrap and the opencode harness are required for runtime probes",
)


def _run(
    command: list[str],
    *,
    workspace: Path,
    home: Path,
    env_extra: dict[str, str] | None = None,
    stdin: str | None = None,
    read_only: tuple[Path, ...] = (),
) -> subprocess.CompletedProcess[str]:
    # Same mounts and environment policy as live execution: no repository
    # bind and no source-tree PYTHONPATH workaround (S06).
    argv = ev._sandbox_argv(command, workspace=workspace, home=home, read_only=read_only)
    return subprocess.run(
        argv,
        cwd=workspace,
        input=stdin,
        capture_output=True,
        text=True,
        timeout=180,
        env=ev._sandbox_env(home=home, extra=env_extra or {}),
    )


def _python_env() -> dict[str, str]:
    return {"PYTHONDONTWRITEBYTECODE": "1"}


@pytest.fixture
def sandbox_dirs(tmp_path: Path) -> tuple[Path, Path]:
    home = tmp_path / "home"
    home.mkdir()
    return tmp_path, home


def test_harness_and_python_runtime_inside_sandbox(sandbox_dirs: tuple[Path, Path]) -> None:
    workspace, home = sandbox_dirs
    harness = _run([OPENCODE, "--version"], workspace=workspace, home=home)
    assert harness.returncode == 0
    assert "opencode v" in harness.stdout
    packages = _run(
        [
            sys.executable,
            "-c",
            "import terse, mcp, pytest; print('runtime-ok')",
        ],
        workspace=workspace,
        home=home,
        env_extra=_python_env(),
    )
    assert packages.returncode == 0, packages.stderr
    assert "runtime-ok" in packages.stdout


def test_terse_cli_operations_inside_sandbox(sandbox_dirs: tuple[Path, Path]) -> None:
    root, home = sandbox_dirs
    workspace = root / "ws"
    workspace.mkdir()
    (workspace / "alpha.py").write_text(
        "def alpha():\n    return 42\n\n\ndef beta():\n    return alpha() + 1\n",
        encoding="utf-8",
    )
    base = [sys.executable, "-m", "terse"]
    env = _python_env()

    version = _run([*base, "--version"], workspace=workspace, home=home, env_extra=env)
    assert version.returncode == 0
    assert "terse " in version.stdout

    indexed = _run(
        [*base, "index", "--workspace", str(workspace), "--json"],
        workspace=workspace,
        home=home,
        env_extra=env,
    )
    assert indexed.returncode == 0, indexed.stderr
    assert json.loads(indexed.stdout)["generation"] >= 1

    context = _run(
        [*base, "context", "--workspace", str(workspace), "--query", "alpha", "--json"],
        workspace=workspace,
        home=home,
        env_extra=env,
    )
    assert context.returncode == 0, context.stderr
    assert json.loads(context.stdout)["bundle"]["items"]

    filtered = _run(
        [*base, "filter-output", "--workspace", str(workspace)],
        workspace=workspace,
        home=home,
        env_extra=env,
        stdin=json.dumps(
            {
                "workspace": str(workspace),
                "tool_name": "bash",
                "output": "FAILED test_x.py::test_y - AssertionError: boom\n"
                + "E   AssertionError: boom\n" * 200,
            }
        ),
    )
    assert filtered.returncode == 0, filtered.stderr
    assert "action" in json.loads(filtered.stdout)

    status = _run(
        [*base, "status", "--workspace", str(workspace), "--json"],
        workspace=workspace,
        home=home,
        env_extra=env,
    )
    assert status.returncode == 0, status.stderr
    assert json.loads(status.stdout)["store"] == "ok"


def test_exact_recovery_inside_sandbox(sandbox_dirs: tuple[Path, Path]) -> None:
    root, home = sandbox_dirs
    workspace = root / "ws"
    workspace.mkdir()
    source = workspace / "alpha.py"
    source.write_text("def alpha():\n    return 1\n", encoding="utf-8")
    script = f"""
from pathlib import Path
from terse.application import TerseService
svc = TerseService(Path({str(workspace)!r}))
svc.index()
_, sources, _, _ = svc.store.load_snapshot()
src = next(s for s in sources if s.relpath == "alpha.py")
first = svc.recover(src.ref_id)
assert first.status == "ok" and first.data == b"def alpha():\\n    return 1\\n", first
Path({str(source)!r}).write_text("def alpha():\\n    return 2\\n")
svc.index()
old = svc.recover(src.ref_id, expected_version=src.version_digest)
assert old.status == "stale", old
print("recovery-ok", src.ref_id, first.status, old.status)
"""
    result = _run(
        [sys.executable, "-c", script],
        workspace=workspace,
        home=home,
        env_extra=_python_env(),
    )
    assert result.returncode == 0, result.stderr
    assert "recovery-ok" in result.stdout


BRIDGE_HARNESS = """
const ws = process.argv[2];
const python = process.argv[3];
const bridge = (await import("./bridge/index.ts")).default;
const registered = [];
const ctx = {
  options: { enabled: true, pythonCommand: python, snapshotOriginal: true, timeoutMs: 15000 },
  location: { directory: ws },
  tool: {
    hook: async (name, fn) => {
      registered.push({ name, fn });
      return { dispose: async () => {} };
    },
  },
  session: { hook: async () => ({ dispose: async () => {} }) },
};
await bridge.setup(ctx);
const hook = registered.find((r) => r.name === "execute.after");
const event = { status: "completed", tool: "bash", result: process.env.TERSE_TEST_OUTPUT };
await hook.fn(event);
console.log(JSON.stringify({
  prefix: String(event.result).slice(0, 20),
  has_failure: String(event.result).includes("test_alloc"),
}));
"""


def test_bridge_transforms_tool_output_inside_sandbox(
    sandbox_dirs: tuple[Path, Path],
) -> None:
    """Bridge operation, not just plugin loading: a real transform + recovery."""
    root, home = sandbox_dirs
    bun = shutil.which("bun")
    if bun is None:
        pytest.skip("bun runtime required to execute the bridge fixture")
    bun_exe = str(Path(bun).resolve())
    project = root / "project"
    project.mkdir()
    ev.install_terse_arm(project)
    work = project / "fixture"
    (work / "bridge").mkdir(parents=True)
    shutil.copyfile(
        project / ".opencode" / "plugins" / "terse" / "index.ts",
        work / "bridge" / "index.ts",
    )
    (work / "harness.ts").write_text(BRIDGE_HARNESS, encoding="utf-8")
    output = (
        "tests/test_pad.py .....\n" * 40
        + "FAILED tests/test_a.py::test_alloc - assert 112 == 128\n"
        + "E       assert 112 == 128\n"
        + "========================= 1 failed, 3 passed in 0.42s =========================\n"
    )
    result = _run(
        [bun_exe, str(work / "harness.ts"), str(project), sys.executable],
        workspace=project,
        home=home,
        env_extra={
            "TERSE_TEST_OUTPUT": output,
            "PATH": f"{Path(bun_exe).parent}:{ev.SANDBOX_PATH}",
        },
        read_only=(Path(bun_exe).parent.parent,),
    )
    assert result.returncode == 0, result.stderr
    payload = json.loads(result.stdout.strip().splitlines()[-1])
    assert payload["prefix"].startswith("terse-filtered:")
    assert payload["has_failure"] is True


def test_project_bridge_loads_only_in_the_terse_arm(sandbox_dirs: tuple[Path, Path]) -> None:
    root, home = sandbox_dirs
    command = [OPENCODE, "--standalone", "--print-logs", "--log-level", "debug", "debug", "agents"]
    for arm in ("native", "terse"):
        project = root / arm
        project.mkdir()
        if arm == "terse":
            ev.install_terse_arm(project)
        result = _run(command, workspace=project, home=home)
        assert result.returncode == 0, result.stderr
        loaded = [
            line
            for line in result.stderr.splitlines()
            if "loading plugin" in line and ".opencode/plugins/terse" in line
        ]
        if arm == "terse":
            assert loaded, result.stderr[-800:]
        else:
            assert not loaded, result.stderr[-800:]
