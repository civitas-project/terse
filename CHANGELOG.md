# Changelog

All notable changes to **Terse** are documented in this file.

- **SemVer tags & docs:** `v0.1.0-alpha.1` (`0.1.0-alpha.1`)
- **Python distribution (PEP 440):** `0.1.0a1`

## [Unreleased]

### Added
- **Persistent worker transport (OpenCode bridge, opt-in):** `transport: "worker"` keeps one `python -m terse worker --workspace ROOT` child per plugin instance, speaking NDJSON v1 over a private pipe with bounded framing, strict validation, one in-flight request, a bounded FIFO and a single deadline covering startup and queue wait. Default stays one-shot.
- **Adaptive context rendering (opt-in `--adaptive-rendering`):** typed rendering decisions in the pure core (header-once CSV tables only when they round-trip, verbatim spans with provenance outside, compact JSON for structured data); legacy text is the default and the fallback. `render_text` now also tables homogeneous file metadata (with explicit row-index body attachment) and the Turn-0 grounding summary when the complete adaptive assembly is smaller.
- **Bridge renderer option (OpenCode, opt-in):** `adaptiveRendering: true` forwards the private `adaptive` field for V1/V2 and both transports. Only the literal boolean `true` enables it; transport selection never enables rendering.
- **Evaluation oracle v2 (`rows-v1` contract):** the paired evaluator now requires one complete JSON response with typed, immutable number tokens (`parse_int`/`parse_float` callbacks retaining the exact lexeme and grammar category), path and symbol in the same record, exact field/multiplicity matching and a versioned report. Ordinary strings such as `"float:1e-400"`, decoy rows, fenced output, duplicate decoded keys, non-finite constants and excess nesting are rejected. Results from the previous evaluator are labelled incompatible instead of being regraded.
- **Per-request bridge records:** the embedded Bun runner keys every request before dispatch (`run`, `phase`, `workload`, `trial`, `hook`, `transport`, `renderer`, `ordinal`), so completion order can never reassign a measurement. Recovery is verified per request against that request's original bytes (with a shared blob cache), the authoritative marker is checked even when the input contains a fake blob string, and pass-through results are compared exactly. Diagnostics carry keys and reasons, never prompts or payloads.
- **Qualification schema v2:** a versioned report plus a manifest of required workloads, phases, arms, renderer scenarios, mixed-burst orders and sustained requests. Statuses are separate for worker-with-legacy, adaptive on one-shot, adaptive on worker and the combined configuration; missing evidence is `insufficient evidence`, and old aggregate-only reports cannot be promoted retroactively.
- **Token accounting:** UTF-8 bytes, the explicit `bytes/4-estimate`, exact tokenizer counts (only when a verified local tokenizer is injected; none is bundled) and provider-reported usage are now separate fields. Provider events are deduplicated by `(provider, request_id, attempt_id)` with coverage shown, retries billed once per attempt and zero accepted tasks keeping cost undefined.
- **Executable paired evaluator:** `benchmarks/adaptive_live_eval.py` now runs pairs through one shared execution path with an injectable transport, describes each arm's exact bridge options before dispatch, and has a guarded live route (authorization plus spend limits checked before any subprocess) that prepares the workspace through the existing evaluator installers and sandbox runner.
- **Shared wire fixtures** (`tests/fixtures/worker_wire/wire_cases.json`) consumed by both the Python protocol tests and the Bun bridge tests.

### Fixed
- **Visible-meaning evidence is now required, not assumed (audit M28):** the embedded Bun runner captures the actual model-visible text transiently (popped before any report is written) and separates markers added by the transform from blob-like strings already present in the input. A changed result with no visible text is `UNPROVEN`, never a pass. JSON meaning is compared with distinct typed literal tokens (`-0` vs `0`, `1` vs `true`, `1.20E+003` vs `1200`, `"float:1e-400"` vs a number, nested included) and log fixtures must retain failure names, assertion details and summary counts. Pass-through results are checked against the parent's own digest of the original bytes.
- **The qualification gate rejects contradictory evidence (audit M29):** unexpected transforms on pass-intended requests, negative counts, inconsistent percentiles (`p50 > p95`), unproven visible meaning, unknown renderer arms, a stale candidate digest, mismatched context-table body association, and a missing V1 `tool.execute.after` or V2 `execute.after` hook run now block promotion. The V1 hook generation is exercised as a real Bun bridge run, separately from V2.
- **Usage counters are validated (audit M27):** negative counters, a provider total below its component sum, and a subset category exceeding its superset are rejected instead of silently summed. `Aggregation.full_total` is defined only when no attempt's usage is missing.
- **The live evaluator cannot present a soft limit as a guarantee (audit M27):** one nonempty model is resolved with CLI/environment conflicts rejected, one monotonic deadline covers both arms, all trials and retries, remaining time is passed to the blocking layer, and a shared budget ledger reserves an upper bound before dispatch and reconciles observed usage. Strict live mode is refused (with the reason) when the agent command exposes no hard token cap; the OpenCode standalone command has none.

- **Quadratic worker frame scanning:** `FrameSplitter.feed` resumes scanning where the previous read stopped instead of rescanning the accumulated prefix on every small read.
- **Secret-scan cost on large payloads:** `looks_sensitive` runs cheap necessary-condition prefilters before its regexes, and the pytest summary scan skips lines that cannot contain a summary, preserving every verdict while cutting the measured near-limit filtering cost by roughly 5x.
- **Exact JSON literals are never reserialized:** the adaptive JSON path now removes only whitespace outside strings after strict validation with number tokens retained as text. `1e-400`, `1e400`, `1.234567890123456789`, `-0`, `-0.000`, `1.20E+003` and `9007199254740993` keep their exact spelling, as do key order, escapes, Unicode and string whitespace. Duplicate decoded keys, non-finite constants, invalid syntax, unpaired surrogates and excess nesting keep the original.
- **Locally oversized worker requests are isolated:** the bridge measures the complete encoded envelope (ID, metadata and escapes, excluding the terminating LF) against the 8 MiB per-frame bound before queue admission. An oversized job never starts/touches the child, never fails the generation and never strands queued eligible work; it is never retried through one-shot.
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
