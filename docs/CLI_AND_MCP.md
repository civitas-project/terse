# CLI & MCP Reference

## Common Commands (Cheat Sheet)

| Goal | Command |
|---|---|
| Set up Terse in a project | `terse setup --workspace /path/to/project` |
| Verify plugins, MCP, and index health | `terse doctor --workspace /path/to/project` |
| Run the local proxy (OpenCode / Claude / Codex) | `terse intercept --workspace /path/to/project --upstream <url> --profile balanced --record .terse/intercept.jsonl` |
| View measured token savings and cache stats | `terse stats --workspace /path/to/project` |
| Fetch exact original lines from a `blob:` handle | `terse recover --workspace /path/to/project --ref blob:<sha256> --pattern "FAILED"` |
| Remove Terse cleanly from a project | `terse uninstall --harness <agy\|opencode> --workspace /path/to/project` |

All commands accept `--workspace <path>` (defaults to `.`) and `--json` for schema-versioned machine output (`{"version": 1, ...}`).

---

## 1. Setup, Diagnostics & Stats

### `terse setup`
One-step project onboarding: detects installed harnesses (`opencode`, `antigravity`/`agy`), writes project-local plugin and hook files (plus `opencode.json` MCP), builds the SQLite code index, and prints a readiness check.

```sh
terse setup --workspace .                       # auto-detect installed harnesses
terse setup --harness agy --workspace .         # Antigravity plugin + MCP + index
terse setup --harness opencode --workspace .    # OpenCode bridge + MCP + index
terse setup --dry-run --json                    # preview changes without writing
```

### `terse doctor`
Checks harness binaries (`opencode`, `agy`/`antigravity`, `claude`, `codex`), versions, capability states, workspace index health, MCP config, and runs live `agy plugin validate --strict --json` when applicable.

```sh
terse doctor --workspace .                      # default: all active harnesses
terse doctor --harness agy --workspace . --json
```

### `terse install` / `terse uninstall`
Project-scoped install and uninstall tracked with SHA-256 ownership manifests and backups under `.terse/backups/`.

```sh
terse install --harness agy --workspace . [--dry-run] [--force]
terse install --harness opencode --with-mcp --workspace . [--dry-run] [--force]
terse uninstall --harness agy --workspace . [--dry-run]
```

### `terse stats`
Summarizes wire byte savings, compiler reductions (`schema_bytes_saved`, `system_bytes_saved`, `tools_pruned`, `epoch_compactions`, `groundings`), provider-reported token usage, cache hit ratio, and median/p95 latency from JSONL proxy logs.

```sh
terse stats --workspace .                       # reads .terse/intercept.jsonl
terse stats --record /path/to/log.jsonl --json
```

---

## 2. Context Retrieval & Exact Recovery

```sh
terse index --workspace .
terse status --workspace .
terse context --workspace . --query compute_discount --fidelity auto --budget 2500
terse recover --workspace . --ref blob:<sha256> --pattern "FAILED" --context-lines 2
terse recover --workspace . --ref blob:<sha256> --line-start 1 --line-end 40
terse purge --workspace . [--all]
```

Key options:
- `context`: `--anchor <name>`, `--fidelity auto|L1|L2|L3` (`L1` = compact outline/signatures, `L2` = focused excerpts, `L3` = wider source context), `--budget <tokens>`, `--high-risk`, `--expand-hops 2`, `--max-candidates 64`.
- `recover`: `--ref <blob:sha256 | src_...>`, `--version <sha256>`, `--start`/`--end` (byte slice), `--line-start`/`--line-end`, `--pattern <substring>`, `--context-lines 2`, `--max-bytes <n>`.

### Checkpoints & Handoffs

Save structured task notes and pass bounded context cleanly to another run or agent:

```sh
terse checkpoint save --workspace . --task-id t1 --objective "Fix tax calculation" \
  --decision "Apply discount before tax" --next-step "Re-run pytest"
terse checkpoint restore --workspace . --task-id t1
terse handoff --workspace . --objective "Verify discount fix" --query calculate_invoice_total --budget 2000
```

---

## 3. Local HTTP Interceptor (`terse intercept`)

Runs an explicit loopback HTTP proxy (`127.0.0.1` by default; `::1` and `localhost` are also accepted). Serves only paths matching `--protocol` (`auto`, `chat_completions`, `responses`, or `anthropic_messages`).

```sh
terse intercept --workspace . \
  --upstream https://api.example.com/v1/chat/completions \
  --profile balanced \
  --record .terse/intercept.jsonl
```

### Profiles

Start with `balanced`. Use `observe` when you want baseline telemetry without changing requests, or `max` on short sessions where shrinking unused system-prompt sections outweighs KV-cache warm-up.

| Profile | Equivalent Flags | Behavior |
|---|---|---|
| `--profile observe` | Read-only relay | Pass-through proxy + usage/byte logging only; zero payload edits (same as omitting `--optimize`) |
| `--profile balanced` | `--optimize --recovery-surface mcp --active-context --prune-tools --epoch-watermark-tokens 1800` | Recommended default; leaves the `system` prompt untouched |
| `--profile max` | `balanced` + `--trim-system-prompt` | Also strips dead Code Mode / Skills doc blocks for tools that were already pruned |

Additional proxy flags:
- `--host 127.0.0.1`, `--port 8765`, `--timeout 60.0`, `--stream-idle-timeout 300`
- `--grounding-budget-tokens 1200`
- `--no-active-context` / `--no-prune-tools` (fall back to conservative tool-output reduction only)
- `--protocol-caching` / `--no-protocol-caching` (enabled automatically on Anthropic `/v1/messages` when active context is enabled)
- `--stateful-responses` (opt-in `/v1/responses` delta continuation via `previous_response_id`)
- `--adaptive-rendering` / `--no-adaptive-rendering` (opt-in compact rendering of eligible structured tool output; legacy stays the default and the fallback). For raw JSON, only whitespace outside strings is removed after strict validation: numeric lexemes (`1e-400`, `-0`, `1.234567890123456789`), escapes, Unicode, key spelling and key order are preserved exactly; duplicate keys, non-finite constants, invalid syntax or unpaired surrogates keep the original text.
- `--record <path>`, `--record-decisions`

`terse context` also accepts `--adaptive-rendering` for its text output; the versioned `--json` envelope is unchanged.

---

## 4. Private Bridge Transports

These subcommands exist for the harness integrations and are not part of the public interface:

- `terse filter-output --workspace .` (stdin JSON in, one JSON reply out): the one-shot transport used by the bridge.
- `terse worker --workspace .`: the persistent NDJSON v1 worker. The workspace is bound once at startup; each frame is one UTF-8 JSON object plus LF, with strict validation, bounded frames (8 MiB), one request in flight, a 60 s idle deadline, and a clean `bye` on shutdown. stdout carries protocol only; stderr carries bounded diagnostics without content.

---

## 5. MCP Stdio Server (`terse mcp`)

Runs an official Python MCP server over stdio bound strictly to `--workspace`:

```sh
TERSE_SNAPSHOT_BLOBS=1 terse mcp --workspace .
```

Exposes exactly two read-only query tools:
1. `context(query="", anchors=None, fidelity="auto", budget_tokens=None, high_risk=False, expand_hops=2, max_candidates=64)`: Returns versioned AST spans and excerpts with explicit coverage status (`full`, `partial`, `unknown`, or `blocked`).
2. `recover(ref, version=None, start=None, end=None, line_start=None, line_end=None, pattern=None, context_lines=2, max_bytes=None)`: Returns exact retained bytes or targeted line/pattern slices, or reports `stale`, `expired`, `unavailable`, or `denied`.

---

## 6. Environment Variables

| Variable | Effect |
|---|---|
| `TERSE_SNAPSHOT_BLOBS=1` | Store exact original bytes under `.terse/blobs/` before reducing outputs (required for hook and proxy reductions) |
| `TERSE_AGY_GROUNDING=0` | Disable Antigravity `PreInvocation` Turn-0 repo map while keeping hooks installed |
| `TERSE_AGY_POST_TOOL=0` | Disable Antigravity `PostToolUse` replacement (observe-only) |
| `TERSE_EVAL_RECORD_DECISIONS=1` | Save per-message optimization decisions in SQLite for benchmark audits |
| `TERSE_EVAL_RUN_ID=<id>` | Correlate MCP `recover` telemetry to a benchmark run ID |
| `TERSE_LIVE_EVAL=1` | Explicit authorization for a live (paid) evaluation; refused without it |
| `TERSE_EVAL_MODEL=<model>` | Model used by a live evaluation; passing a different `--model` is a conflict and refuses the run |
| `TERSE_EVAL_MAX_TOKENS=<n>` | Live spend limit for the shared budget ledger (required together with the wall limit; a value that the agent command cannot enforce is reported as a soft threshold, and strict live mode is refused) |
| `TERSE_EVAL_MAX_WALL_SECONDS=<n>` | One monotonic run deadline shared by both arms, all trials and retries (required together with the token limit) |

---

## 7. JSON Output & Exit Codes

Pass `--json` to any CLI command for versioned machine-readable output (`{"version": 1, ...}`).

Standard exit codes:
- `0`: Success (`ok` or `partial` bundle)
- `2`: Stale, expired, unavailable, budget-blocked, or invalid argument
- `3`: Policy denied, missing target, or install conflict
- `4`: Internal or corrupt-store error
