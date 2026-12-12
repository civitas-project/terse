# Repository Agent Instructions (`terse`)

**Owner:** Dzulkifli Anwar (`@dzul-x64`)  
**Scope:** Applies to the entire `terse` repository (`/`)

## Key Paths & Layer Boundaries

- `src/terse/core/`: **Pure functional core (Python >= 3.12 stdlib only).** No I/O, network, SQLite, OS environment mutation, subprocesses, or third-party imports (enforced by `tests/test_import_boundary.py`). See [docs/ARCHITECTURE.md](docs/ARCHITECTURE.md) and [ADR-0001](docs/adr/0001-pure-stdlib-core-and-layer-boundaries.md).
- `src/terse/*.py`: Outer adapters (workspace discovery, parsing, SQLite containment, `TerseService`, CLI, MCP server, hooks, installer, and loopback HTTP interceptor).
- `bridges/opencode/index.ts`: Thin V1/V2 OpenCode transport shim (packaged into wheels as `terse/_bridges/opencode/index.ts`).
- `benchmarks/` & `tests/`: Paired evaluator, offline fixture runner, and unit/contract/bridge test suites.

## Verification Commands

Use the authoritative checks in [.github/workflows/verify.yml](.github/workflows/verify.yml) and [CONTRIBUTING.md](CONTRIBUTING.md):

```sh
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src/terse
uv run pytest -q
```

## Editing Limits & Stop-and-Ask Rules

- **Never** add third-party dependencies or filesystem/network side effects inside `src/terse/core/`.
- **Never** bypass authority isolation (`SessionStart` system-channel injection remains unconditionally disabled; untrusted workspace context rides non-system data slots) or emit reduced output before verifying exact `blob:<sha256>` retention.
- **Never** trigger paid live model evaluations (`TERSE_LIVE_EVAL=1`), publish releases, modify global user config (such as `~/.gemini/` or `~/.config/`), or push/force-push git history without explicit user authorization.
- **Never** add new dependencies without updating [docs/DEPENDENCIES.md](docs/DEPENDENCIES.md) and running `uv lock --check`.
