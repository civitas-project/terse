"""Layer boundary & acyclic import enforcement (ADR-0001).

The functional core (`src/terse/core/`) uses an explicit allowlist of pure
Python standard-library modules plus `terse.core.*`. No relative escapes,
dynamic `importlib`, side-effectful stdlib I/O/network modules, or outer
adapter/third-party imports are permitted. All first-party modules under
`src/terse/` must also form an acyclic import graph.
"""

from __future__ import annotations

import ast
import sys
from pathlib import Path

SRC_ROOT = Path(__file__).resolve().parent.parent / "src" / "terse"
CORE_DIR = SRC_ROOT / "core"

FORBIDDEN_STDLIB = frozenset(
    {
        "asyncio",
        "ctypes",
        "http",
        "importlib",
        "multiprocessing",
        "os",
        "shutil",
        "socket",
        "sqlite3",
        "subprocess",
        "tempfile",
        "threading",
        "urllib",
    }
)
ALLOWED_CORE_TOPLEVEL = (frozenset(sys.stdlib_module_names) | {"__future__"}) - FORBIDDEN_STDLIB


def _extract_imports(path: Path) -> tuple[set[str], int]:
    tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
    imports: set[str] = set()
    relative_escapes = 0
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                imports.add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0:
                if node.level > 1:
                    relative_escapes += 1
                continue
            if node.module:
                imports.add(node.module)
    return imports, relative_escapes


def test_core_files_exist() -> None:
    names = {p.name for p in sorted(CORE_DIR.glob("*.py"))}
    assert {
        "__init__.py",
        "information.py",
        "context.py",
        "lifecycle.py",
        "optimization.py",
        "evaluation.py",
        "interception.py",
        "measurement.py",
        "protocols.py",
    } <= names


def test_core_imports_only_pure_stdlib_allowlist() -> None:
    offenders: dict[str, list[str]] = {}
    for path in sorted(CORE_DIR.glob("*.py")):
        imports, escapes = _extract_imports(path)
        bad: list[str] = []
        if escapes:
            bad.append(f"relative_escape(level>1)={escapes}")
        for mod in sorted(imports):
            if mod == "terse.core" or mod.startswith("terse.core."):
                continue
            top = mod.split(".", 1)[0]
            if top not in ALLOWED_CORE_TOPLEVEL:
                bad.append(mod)
        if bad:
            offenders[path.name] = bad
    assert offenders == {}


def test_first_party_import_graph_is_acyclic() -> None:
    module_files: dict[str, Path] = {}
    for path in sorted(SRC_ROOT.rglob("*.py")):
        rel = path.relative_to(SRC_ROOT.parent).with_suffix("")
        parts = list(rel.parts)
        if parts[-1] == "__init__":
            parts = parts[:-1]
        module_files[".".join(parts)] = path

    graph: dict[str, set[str]] = {mod: set() for mod in module_files}
    for mod, path in module_files.items():
        imports, _ = _extract_imports(path)
        for imp in imports:
            if imp in module_files and imp != mod:
                graph[mod].add(imp)

    state: dict[str, int] = {}  # 1=visiting, 2=visited
    cycles: list[str] = []

    def dfs(node: str, trail: list[str]) -> None:
        state[node] = 1
        for dep in sorted(graph[node]):
            if state.get(dep) == 1:
                cycles.append(" -> ".join([*trail, dep]))
            elif state.get(dep) is None:
                dfs(dep, [*trail, dep])
        state[node] = 2

    for mod in sorted(module_files):
        if mod not in state:
            dfs(mod, [mod])

    assert cycles == []
