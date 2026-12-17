# Changelog

All notable changes to **Terse** are documented in this file.

- **SemVer tags & docs:** `v0.1.0-alpha.1` (`0.1.0-alpha.1`)
- **Python distribution (PEP 440):** `0.1.0a1`

## [Unreleased]

### Added
- **Persistent worker transport (OpenCode bridge, opt-in):** `transport: "worker"` keeps one `python -m terse worker --workspace ROOT` child per plugin instance, speaking NDJSON v1 over a private pipe with bounded framing, strict validation, one in-flight request, a bounded FIFO and a single deadline covering startup and queue wait. Default stays one-shot.
- **Adaptive context rendering (opt-in `--adaptive-rendering`):** typed rendering decisions in the pure core (header-once CSV tables only when they round-trip, verbatim spans with provenance outside, compact JSON for structured data); legacy text is the default and the fallback.
- **Shared wire fixtures** (`tests/fixtures/worker_wire/wire_cases.json`) consumed by both the Python protocol tests and the Bun bridge tests.

### Fixed
- **Deduplication identity is now conservative:** exact path strings (no destructive `strip`/`lstrip`), decoded semantic selectors (`offset`/`limit`/`start`/`end`/`ref`/`version`) as part of identity, full SHA-256 with byte-equality verification, and slice-aware supersession. Duplicate stubs are never anchored to other stubs or committed stubs, and a partial read can no longer supersede a disjoint slice.

### Changed
- New session digests are written as full SHA-256 values; legacy 16-hex persisted values remain readable.

## [0.1.0-alpha.1] - 2026-12-12

Initial public alpha release under the `terse` codename.

### Added
- **Pure-stdlib Functional Core (`src/terse/core/`):**
  - Relevance scoring, dependency-graph expansion, and L1/L2/L3 budget packing (`context.py`, `information.py`)
  - Evidence-preserving test/diagnostic filters (`pytest`, `cargo test`, `go test`, `jest`/`vitest`/`bun test`, compiler errors, `git status`/`diff`, `rg`), structural source-file folding, and compact workspace maps (`optimization.py`)
  - Multi-protocol lossless IR codecs (`protocols.py`) for `/v1/chat/completions`, `/v1/responses`, and `/v1/messages` with non-coding tool-schema pruning, schema compaction, optional Anthropic `cache_control` breakpoints, opt-in `previous_response_id` delta continuation, and `verify_active_request()` integrity checks
  - Multi-turn dedup, pre-edit supersession, and KV-cache-aware epoch compaction (`interception.py`)
  - Structured measurement contracts (`schema_version`, `event`, `recorded_at`, monotonic latency spans) and evaluation gates (`measurement.py`, `evaluation.py`)
- **Workspace Containment & Recovery (`src/terse/storage.py`, `discovery.py`, `parsers.py`, `application.py`):**
  - POSIX `dir_fd`/`O_NOFOLLOW` containment inside `.terse/` (`terse.db` with FTS5 + SHA-256 blobs)
  - Strict deny policy on secrets (`.env*`, private keys, credentials) and `.git/`
  - Exact `blob:<sha256>` retention prior to reduction and targeted slice/pattern recovery
- **Harness Integrations & Boundary Surfaces (`cli.py`, `mcp_server.py`, `hooks.py`, `installer.py`, `interceptor.py`):**
  - Project-scoped Antigravity (`agy`) native plugin (`.agents/plugins/terse/`) with Turn-0 `PreInvocation` grounding, `PostToolUse` reduction (`run_command`, `read_file`, `view_file`, `grep_search`), and stdio MCP (`context`, `recover`)
  - OpenCode V1/V2 bridge (`.opencode/plugins/terse/index.ts`), Claude Code / Codex installers, `terse setup`, `terse doctor`, `terse stats`, and bounded loopback HTTP proxy (`terse intercept` with `observe`, `balanced`, `max` profiles)

### Limitations & Alpha Notes
- **POSIX Only:** Requires POSIX `dir_fd` and `O_NOFOLLOW` filesystem primitives (Linux and macOS); Windows is unsupported.
- **API & Schema Stability:** CLI `--json` (`version: 1`) and `.terse/terse.db` schemas may evolve during `0.1.0a*` pre-releases (`terse purge --all && terse index` cleanly rebuilds workspace state).
- **Live Verification Scope:** OpenCode (`opencode v2.5.1` + `9router`, 24 pairs) and Antigravity (`agy 1.5.29` + `gemini-4-hydrogen-medium`, 3 pairs) were verified live; Claude Code, Codex, `/v1/messages`, and `/v1/responses` are fixture- and TCP-verified only.
