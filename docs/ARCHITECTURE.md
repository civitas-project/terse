# Terse Architecture

**Version:** `0.1.0-alpha.1` (`terse 0.1.0a1`)  
**Goal:** Cut total tokens used by coding agents without losing data integrity, task correctness, security, or privacy.

## Overview

```text
  Coding Agent (agy / OpenCode / Claude Code / Codex)
        │
        ├──► Hooks / Plugin (hooks.py, bridges/opencode/index.ts)
        │         │
        └──► Loopback Proxy (interceptor.py)
                  │
                  ▼
       Workspace Engine (TerseService, parsers.py, storage.py)
        ├── Pure Core Logic (src/terse/core/*.py: stdlib only)
        └── Local Containment (.terse/terse.db + .terse/blobs/)
```

Terse sits beside your existing coding harness instead of replacing its execution loop or permissions. Every reduction must pass two rules before changing anything the model sees: exact original bytes must already be safely stored on disk, and workspace data must never be promoted into `system` instructions.

---

## 1. Core Invariants & Test Coverage

| Invariant | Rule | Verified By |
|---|---|---|
| **Pure Standard-Library Core** | `src/terse/core/` imports Python `>= 3.12` pure stdlib + `terse.core.*` only (allowlist-enforced, zero I/O or third-party deps). | `tests/test_import_boundary.py` |
| **Exact Recovery Before Reduction** | No reduced output is emitted with `blob:<sha256>` until exact original bytes are written and verified in `<workspace>/.terse/blobs/`. | `tests/test_recover.py`, `tests/test_residual_b05.py`, `tests/test_residual_d02.py`, `tests/test_interceptor.py` |
| **Authority Isolation (Non-System Data)** | Grounding and checkpoints never enter `system` / `systemMessage` slots (`SessionStart` stays `{}`). Turn-0 grounding rides user-role `<terse-workspace-context trust="untrusted-data">`. | `tests/test_hooks.py`, `tests/test_protocols.py`, `tests/test_residual_b09.py`, `tests/test_antigravity_and_polish.py` |
| **Fail-Open Safety** | Hook adapters, the OpenCode TypeScript bridge, and the proxy pass original payloads through untouched if recovery, authority, or format checks fail. | `tests/test_hooks.py`, `tests/test_opencode_bridge.py`, `tests/test_ses_hardening.py` |
| **Observe Default & Bounded Proxy Admission** | `terse intercept` is read-only unless `--optimize` (or `balanced`/`max`) is passed with a recovery surface, and caps payload size and concurrency (`503` when overloaded). | `tests/test_interceptor.py`, `tests/test_interceptor_http.py`, `tests/test_ses_hardening.py` |
| **POSIX Least-Privilege Storage** | `.terse/terse.db` and blobs use `dir_fd` / `O_NOFOLLOW` containment, block `.git`/`.env*`/private keys, and omit prompts or auth headers from logs. | `tests/test_security.py`, `tests/test_persistence.py`, `tests/test_residual_b04.py`, `tests/test_residual_b06.py` |

---

## 2. Module Layout & Dependency Direction

| Layer | Modules | Responsibility | Allowed Dependencies |
|---|---|---|---|
| **Pure Functional Core** | `src/terse/core/{information,context,optimization,protocols,interception,lifecycle,measurement,evaluation}.py` | Relevance scoring, budget packing (`L1`/`L2`/`L3`), output filters, file folding, IR codecs, schema pruning, epoch compaction, usage contracts | Python `>= 3.12` pure stdlib + `terse.core.*` |
| **Workspace Engine** | `src/terse/{discovery,parsers,storage,application}.py` | Symlink-safe walk, AST/lexical parsing, `dir_fd` SQLite FTS5 + blobs, `TerseService` use cases | Pure core + stdlib (`sqlite3`, `os`, `ast`) |
| **Harness Adapters** | `src/terse/{hooks,installer}.py`, `bridges/opencode/index.ts` | Conflict-safe manifests/backups, `agy`/Claude/Codex hooks, OpenCode V1/V2 bridge | `TerseService`, pure core (no proxy imports) |
| **Boundary Surfaces** | `src/terse/{cli,mcp_server,interceptor}.py` | CLI subcommands, bounded stdio MCP (`context`, `recover`), loopback ASGI HTTP proxy | `TerseService`, harness adapters, pure core (`cli` imports `storage` only for `CorruptStoreError`) |

---

## 3. Representative Request Flow (Proxy & Recovery)

1. **Ingress & Admission (`interceptor.py`):** Harness POSTs `/v1/chat/completions` (or `/v1/responses`, `/v1/messages`) to `127.0.0.1:8765`. `RequestInterceptor.chat_completions()` enforces `max_concurrent_requests` (`503` if busy), caps request bytes via `_read_bounded` (`413` if oversized), and stores a sanitized `x-request-id` in the `CURRENT_REQUEST_ID` `ContextVar`.
2. **Decode & Recovery Check (`core/protocols.py`, `interceptor.py`):** `decode_request()` converts the JSON body into an immutable IR. Before optimizing anything, `verify_recovery_boundary()` confirms end-to-end recovery works through the configured surface (`terse mcp` or `terse cli`).
3. **Compile & Store Snapshots (`application.py`, `core/interception.py`, `core/optimization.py`):** `TerseService` stores original tool and file bytes under `.terse/blobs/` (`O_NOFOLLOW`), computes `<terse-workspace-context trust="untrusted-data">` once on Turn 0, plans compactions with `plan_compilation()`, applies changes to a cloned IR via `apply_active_patches()`, and checks `verify_active_request()` before forwarding.
4. **Upstream Relay & Telemetry (`interceptor.py`, `core/measurement.py`):** `httpx2.AsyncClient` forwards only to `--upstream` (`follow_redirects=False`, `trust_env=False`) with `AsyncExitStack` resource ownership. Completion writes an `InterceptionMeasurement` record (`schema_version: 1`, UTC `recorded_at`, monotonic timings, byte/provider counts only: never prompt text or credentials).
5. **On-Demand Recovery (`mcp_server.py`, `cli.py`):** When the agent calls `recover(ref="blob:<sha256>", pattern=..., line_start=..., line_end=...)`, `TerseService.recover()` re-checks workspace `AuthorizationPolicy` and TTL in SQLite before returning exact verified bytes.

---

## 4. Context Compilation Mechanisms

1. **Starter Workspace Map (Turn 0):** Builds `<terse-workspace-context trust="untrusted-data">` within a `1200`-token budget, limiting sibling helper fan-out (`keep_per_family=4`).
2. **Evidence-Preserving Tool Filters:** Retains failures, tracebacks, summaries, and `blob:<sha256>` handles for `pytest`, `cargo test`, `go test`, `jest`/`vitest`/`bun test`, compiler errors, `git`, and `rg` (outputs `<= 1024 B` pass through unchanged).
3. **Structural File Folding:** Folds source files `>= 2048 B` in allowed paths while preserving line numbers, query matches, and `TODO`/`FIXME` lines.
4. **Multi-Turn Dedup & Epoch Compaction:** In `terse intercept`, removes duplicate tool outputs, supersedes stale reads after edits, and batches historical compactions behind KV-cache watermarks (`1800` and `6000` tokens).
5. **Protocol & Schema Pruning:** Drops unused non-coding tools, trims verbose tool schemas while keeping preconditions, and supports opt-in `--trim-system-prompt`, `--protocol-caching`, and `--stateful-responses`.

---

## 5. Architecture Decision Records

- [ADR-0001: Pure Standard-Library Core and Layered Import Boundaries](adr/0001-pure-stdlib-core-and-layer-boundaries.md)
- [ADR-0002: Authority Isolation and Lossless Recoverable Reduction](adr/0002-authority-isolation-and-recoverable-reduction.md)
- [ADR-0003: Multi-Surface Harness Integration and Bounded Loopback Proxy](adr/0003-multi-surface-harness-integration-and-loopback-proxy.md)
