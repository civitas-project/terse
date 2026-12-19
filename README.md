# Terse

Coding agents burn tokens re-reading large files, pasting passing test logs, and resending unused tool schemas on every turn. **Terse** runs locally beside your agent (Antigravity, OpenCode, Claude Code, or Codex) to cut out that repetitive noise before the model sees it. Every trimmed output stays backed up locally under `.terse/` so the agent can pull exact lines back whenever it needs them.

`Status: Alpha (0.1.0-alpha.1 / PyPI 0.1.0a1) | License: Apache-2.0 | OS: Linux & macOS (POSIX)`

---

## How It Works

```text
Coding Agent (Antigravity / OpenCode / Claude Code / Codex)
   │
   ├─► Native Plugin / Hooks ──► Starter repo map on Turn 0 + trimmed tool outputs
   │
   └─► Optional Local Proxy  ──► Dedups repeated turns, prunes unused tools,
       (127.0.0.1:8765)          and compacts old history cleanly
                                        │
                                        ▼
                            <workspace>/.terse/
                      (SQLite index + exact SHA-256 blobs)
```

1. **Starter repo map (Turn 0):** Sends a compact map of relevant files and symbols on the first turn so the agent stops running blind directory scans.
2. **Smaller tool output and file reads:** Trims noisy command logs (`pytest`, `cargo test`, `go test`, `jest`/`vitest`/`bun test`, compiler errors, `git`, `rg`) down to failures, tracebacks, and summaries, and folds repetitive source file reads.
3. **Exact recovery (nothing lost):** Before shortening anything, Terse writes the exact original bytes to `<workspace>/.terse/blobs/` and leaves a `blob:<sha256>` handle. The agent can fetch any line range or matching pattern back via MCP (`recover`) or CLI (`terse recover`).
4. **Optional local proxy (`terse intercept`):** For agents that let you set a custom model `baseURL` (OpenCode, Claude Code, Codex), a local loopback proxy on `127.0.0.1:8765` also deduplicates repeated tool turns, prunes unused tool schemas, and compacts older history without breaking prompt caching.

**Safety defaults:** Everything stays local to the project directory. Terse never edits global tool configs (`~/.config/`, `~/.gemini/`), never injects workspace files into the `system` prompt, and ignores `.git/`, `.env*`, and private keys.

---

## Measured Results

Tested on paired runs of identical coding tasks where an independent test suite graded pass/fail:

| Setup | Sample Size | Token Savings | Task Pass Rate |
|---|---|---|---|
| **OpenCode + `terse intercept`** (`balanced` / `max`) | 24 matched pairs (48 runs) | **`+51.91%`** / **`+53.37%`** | `21/24` vs `21/24` (0 regressions) |
| **Antigravity (`agy`) Plugin** (Hooks + MCP) | 3 matched pairs (6 runs) | **`+8.60%`** uncached / **`+11.88%`** total context (`-22.7%` tool calls) | `3/3` vs `3/3` |

Live payload measurements on `agy`: a verbose `pytest -v` log dropped from `8,176 B` to `674 B` (`-91.8%`), and a repetitive file read dropped from `4,794 B` to `846 B` (`-82.4%`), with 100% exact slice recovery through MCP. See [Benchmarks & Evidence](docs/BENCHMARKS.md) for the full breakdown and limits.

Offline IPC/renderer requalification makes no model calls and is reported separately in [§3 of the benchmark document](docs/BENCHMARKS.md): matched blocks under a sequential policy with a declared error budget and stopping rule, per-request recovery and visible-meaning verdicts, and a versioned qualification gate with separate statuses per configuration. There is no universal pair count; a fixed-count run is a diagnostic only. Its latency, byte and memory figures are not provider savings or task-quality evidence.

---

## Requirements

- **OS:** Linux or macOS (POSIX only; Windows is unsupported because storage relies on symlink-safe `dir_fd` / `O_NOFOLLOW` containment)
- **Python:** `>= 3.12` (tested on `3.12`, `3.13`, `3.14`)
- **uv:** `>= 0.6`
- **Bun:** `1.4.5` (optional: needed only if you run the local OpenCode TypeScript bridge tests)

---

## Quickstart

### 1. Install Terse

```sh
git clone https://codeberg.org/dzul-x64/terse.git
cd terse
uv sync --locked
```

### 2. Enable Terse in Your Project

Point `--workspace` at the repository where your coding agent works:

```sh
uv run terse setup --workspace /path/to/your-project
uv run terse doctor --workspace /path/to/your-project
```

`terse setup` detects installed coding agents, writes project-local plugin/hook files, and builds the initial code index. Healthy output looks like this:

```text
install harness=antigravity changed=[...] conflicts=[]
index generation=1 files=42 parsed=42 reused=0
ready: agy plugin=True mcp=True plugin_valid=True
```

### 3. Use It With Your Agent

#### Antigravity (`agy`)
Once `terse setup --harness agy --workspace /path/to/your-project` finishes, Antigravity picks up `.agents/plugins/terse/` automatically. No proxy or background server is needed.

#### OpenCode / Claude Code / Codex (With Local Proxy)
After running `terse setup --harness opencode --workspace /path/to/your-project`, start the local proxy in one terminal and point your agent's provider `baseURL` at `http://127.0.0.1:8765/v1`:

```sh
uv run terse intercept --workspace /path/to/your-project \
  --upstream https://api.example.com/v1/chat/completions \
  --profile balanced \
  --record .terse/intercept.jsonl
```

Check token savings and cache hit rates after running a task:

```sh
uv run terse stats --workspace /path/to/your-project
```

#### Opt-in transports and renderers

Both are off by default and can be rolled back independently:

- **Persistent worker (OpenCode bridge):** set the `transport: "worker"` plugin option to keep one `terse worker` child per plugin instance instead of spawning per tool result. Remove the option or set `"oneshot"` to roll back.
- **Adaptive rendering (bridge / proxy / context text):** pass `adaptiveRendering: true` to the OpenCode bridge, or `--adaptive-rendering` to `terse intercept` / `terse context`, to let the pure core choose a table, verbatim span or compact JSON when (and only when) it is cheaper and exactly round-trips. Omit the option to roll back; legacy rendering is always the fallback. Only the literal boolean `true` enables the bridge option, and it never changes the selected transport.
- **Bounded worker frames:** each private worker frame is at most 8 MiB of encoded UTF-8 JSON (queue aggregate: 16 MiB). Oversized tool results are rejected locally by the bridge before dispatch and stay unchanged; they are never retried through one-shot.

### 4. Uninstall Cleanly

To remove Terse-managed entries from a project and restore config backups stored under `.terse/backups/`:

```sh
uv run terse uninstall --harness agy --workspace /path/to/your-project
# or
uv run terse uninstall --harness opencode --workspace /path/to/your-project
```

---

## Documentation

- [Harness Integrations](docs/HARNESSES.md): Setup and capabilities for Antigravity (`agy`), OpenCode, Claude Code, and Codex.
- [CLI & MCP Reference](docs/CLI_AND_MCP.md): Cheat sheet, all CLI commands, proxy profiles, MCP tools, and environment variables.
- [Benchmarks & Evidence](docs/BENCHMARKS.md): Full paired benchmark numbers, metric glossary, and scope limits.
- [Architecture & Invariants](docs/ARCHITECTURE.md): Layer boundaries, data flow, and verification mapping.
- [Architecture Decision Records](docs/adr/0001-pure-stdlib-core-and-layer-boundaries.md): [ADR-0001 (Pure Core)](docs/adr/0001-pure-stdlib-core-and-layer-boundaries.md), [ADR-0002 (Isolation & Recovery)](docs/adr/0002-authority-isolation-and-recoverable-reduction.md), [ADR-0003 (Dual Surfaces & Proxy)](docs/adr/0003-multi-surface-harness-integration-and-loopback-proxy.md).
- [Dependencies & Qualification](docs/DEPENDENCIES.md): Stdlib-first decisions, 5-gate dependency audit, and license boundaries.

### Governance

- [Contributing & Verification Checks](CONTRIBUTING.md): Local setup, CI commands, and documentation adoption record.
- [Security Policy](SECURITY.md): Private vulnerability reporting and release handling.
- [Changelog](CHANGELOG.md): Release notes (`0.1.0-alpha.1` / `0.1.0a1`).
- [License (Apache-2.0)](LICENSE): Full Apache License, Version 2.0 text.
- [Agent Instructions](AGENTS.md): Boundaries and rules for automated coding agents working in this repository.
