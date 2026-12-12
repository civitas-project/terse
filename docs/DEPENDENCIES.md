# Software & Dependency Selection Record

**Last Reviewed:** `2026-12-12`  
**Owner:** Dzulkifli Anwar (`@dzul-x64`)  
**Standard:** Aligned with [Software & Library Selection Standard (SSS/LSS)](https://github.com/dzul-x64/software-engineering-standard/tree/main/software-selection-standard)

## 1. Environment & Risk Profile

- **Runtime:** CPython `>= 3.12` (`3.12`, `3.13`, `3.14` verified in CI)
- **Operating Systems:** POSIX only (Linux, macOS; relies on `os.open(..., dir_fd=..., O_NOFOLLOW | O_DIRECTORY)`)
- **Distribution License:** `Apache-2.0` (runtime dependencies must stay compatible with Apache-2.0 and remain GPL/LGPL/MPL-copyfree inside distributed wheels)
- **Architectural Constraint:** `src/terse/core/` remains **100% Python stdlib**; third-party runtime dependencies are isolated to outer boundary layers (`mcp_server.py`, `interceptor.py`).

## 2. Standard-Library-First Choices

| Capability | Chosen Module | Qualification & Gate Summary (5 Hard Gates) |
|---|---|---|
| **Local database & FTS** | `sqlite3` (stdlib) | Embedded SQLite + FTS5 with WAL fallback, `PRAGMA busy_timeout = 5000`, extended error-code retry (`SQLITE_BUSY`/`SQLITE_LOCKED`), zero external daemon/network footprint. Verified by `tests/test_persistence.py`, `tests/test_residual_b06.py`. |
| **CLI parsing** | `argparse` (stdlib) | Zero external dependency cost; stable `--json` subcommand routing across POSIX targets. Verified by `tests/test_cli.py`. |
| **File & process utilities** | `pathlib`, `os`, `ast`, `hashlib`, `json` (stdlib) | Native POSIX `dir_fd` / `O_NOFOLLOW` containment without external bindings. |

## 3. Runtime Dependencies (Locked in `uv.lock`)

Every runtime dependency below passed the 5 hard gates (**Correctness**, **Security** via `uv run pip-audit`, **License** permissive Apache-2.0/MIT/BSD-3-Clause compatibility, **Compatibility** CPython >= 3.12 POSIX, **Maintainability** active upstream) at review date `2026-12-12`:

| Package | Bound (`pyproject.toml`) | Resolved (`uv.lock`) | License | Qualification & Rationale |
|---|---|---|---|---|
| **`mcp`** | `>=2.0,<3` | `2.3.0` | `MIT` | Official Python Model Context Protocol SDK for `terse mcp` stdio server and `_mcp_recover` verification probe. **Bundle review (`LSS-03`):** `mcp 2.3.0` pulls 14 transitive packages (`anyio`, `httpx2`, `jsonschema`, `jsonschema-specifications`, `mcp-types`, `opentelemetry-api`, `pydantic`, `pydantic-core`, `pyjwt`, `python-multipart`, `referencing`, `rpds-py`, `sse-starlette`, `starlette`, `typing-extensions`, `typing-inspection`, `uvicorn`). All resolved transitive packages are permissive (`MIT`/`BSD-3-Clause`/`Apache-2.0`) and covered by `pip-audit`. |
| **`httpx2`** | `>=2.18,<3` | `2.18.1` | `BSD-3-Clause` | Direct dependency of `mcp 2.3.0` (`github.com/pydantic/httpx2`). Reused in `src/terse/interceptor.py` for async loopback-to-upstream streaming (`AsyncClient`, `follow_redirects=False`, `trust_env=False`) instead of introducing a separate `httpx` or `aiohttp` stack. Avoids duplicate HTTP client trees in resolved installs. |
| **`starlette`** | `>=1.10,<2` | `1.10.0` | `BSD-3-Clause` | Specialized low-overhead ASGI router (`Route`, `Request`, `Response`, `StreamingResponse`) for `terse intercept` without FastAPI's OpenAPI/schema layer, aligned with `mcp 2.3.0`'s transitive stack. |
| **`uvicorn`** | `>=0.56,<1` | `0.56.0` | `BSD-3-Clause` | Standard ASGI server required to serve `starlette` on loopback (`127.0.0.1` / `::1` / `localhost`), aligned with `mcp 2.3.0`. |

## 4. Build, Verification & Development Tooling

*Dev and build tools are never required by end consumers installing the wheel, and strictly excluded from distributed packages.*

| Tool | Bound / Pinned | Resolved | License | Purpose & Rationale |
|---|---|---|---|---|
| **`hatchling`** | `>=1.27,<2` | `1.33.0` | `MIT` | PEP 517 build backend supporting deterministic `only-include` sdist allowlists and `force-include` for `_bridges/opencode/index.ts`. |
| **`uv`** | `>=0.6` | `0.13.9` | `MIT` / `Apache-2.0` | Project lockfile (`uv.lock`), isolated builds, and CI verification runner (`uv lock --check`, `uv sync --locked`). |
| **`ruff`** | `>=0.6` | `0.17.6` | `MIT` | Fast linter & formatter covering `E`, `F`, `I`, `UP`, `B`, `SIM` across `src/`, `benchmarks/`, `tests/`. |
| **`mypy`** | `>=1.11` | `2.4.1` | `MIT` | Strict static type checking (`mypy --strict src/terse`); chosen for ecosystem familiarity and CI stability across Python 3.12-3.14. |
| **`pytest`** + **`pytest-cov`** | `>=8.0` / `>=7.1.0` | `9.2.0` / `7.1.0` | `MIT` | Unit, HTTP, SQLite, CLI, and branch-coverage verification harness. |
| **`hypothesis`** | `>=6.100` | `6.170.33` | **`MPL-2.0`** | Property-based and `RuleBasedStateMachine` testing complementing `pytest`. **License Gate Note:** Strictly confined to `[dependency-groups].dev`, never imported by `src/terse/`, and never bundled or redistributed in Terse's Apache-2.0 wheel or sdist. |
| **`pip-audit`** | `>=2.10.1` | `2.10.1` | `Apache-2.0` | Automated PyPI/OSV vulnerability check run in CI. *(Scope limitation: checks Python environment deps; external Bun runtime and isolated build backend deps are pinned separately).* |
| **`mutmut`** | `>=3.10.0` | `3.10.0` | `BSD-3-Clause` | Targeted mutation testing on `src/terse/core/{information,context,optimization}.py`. |
| **`pyperf`** | `>=2.11.0` | `2.11.0` | `MIT` | Specialized process-isolated microbenchmark runner (`benchmarks/bench_runtime.py`) when `timeit` is too noisy. |

## 5. Lifecycle & Requalification Triggers

Every dependency decision above (`Qualified` as of `2026-12-12`) must be re-evaluated when:
1. A major upstream release is adopted (e.g., `mcp >= 3`, `starlette >= 2`, `httpx2 >= 3`).
2. `pip-audit` or an upstream advisory reports an unresolved vulnerability affecting a resolved version.
3. Minimum supported Python version (`requires-python`) or OS support changes.
