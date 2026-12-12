# ADR-0001: Pure Standard-Library Core and Layered Import Boundaries

- **Status:** Accepted (`2026-12-12`)
- **Owner:** Dzulkifli Anwar (`@dzul-x64`)

## Context

Terse compiles source context, filters noisy tool outputs, transforms multi-protocol LLM requests, and scores benchmarks. Mixing SQLite I/O, HTTP proxying, or harness-specific filesystem lookups inside transformation logic makes deterministic property testing, mutation testing, and security reasoning fragile.

## Decision

1. Isolate all pure decision logic, scoring, filtering, structural folding, protocol IR codecs, epoch planning, and usage normalization inside `src/terse/core/`.
2. Restrict `src/terse/core/` to **pure Python >= 3.12 standard library modules only** (explicitly forbidding `os`, `subprocess`, `socket`, `sqlite3`, `asyncio`, `urllib`, `http`, `shutil`, `tempfile`, `importlib`, `threading`, and all third-party packages).
3. Enforce this boundary via an **allowlist** check in [tests/test_import_boundary.py](../../tests/test_import_boundary.py) covering all 8 modules under `src/terse/core/` as well as acyclic package imports across `src/terse/`.
4. Keep filesystem discovery, parsing, SQLite containment, CLI, MCP, hooks, installer, and ASGI HTTP proxying in outer adapter modules (`src/terse/*.py`) and [bridges/opencode/index.ts](../../bridges/opencode/index.ts).

## Consequences

- Core compaction, protocol IR codecs, and authorization policy can be tested deterministically with Hypothesis and `mutmut` without mocks, sockets, or temporary directories.
- Outer adapters must supply timestamps (`recorded_at`, `now_fn`) and resolved workspace paths into the core rather than letting core modules read host state.
