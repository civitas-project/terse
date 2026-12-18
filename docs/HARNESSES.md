# Harness Integrations

Terse supports two integration modes depending on what your coding agent exposes:

1. **Plugin and Hook mode:** Installs locally inside your project repository. Gives the agent a starter repo map on Turn 0, trims repetitive tool outputs and large file reads, and enables exact line/pattern recovery over MCP (`context`, `recover`).
2. **Local Proxy mode (`terse intercept`):** Adds wire-level multi-turn deduplication, unused tool-schema pruning, and KV-cache-safe history compaction whenever a harness lets you set a custom model `baseURL` (whether the harness itself is open-source or closed-source).

---

## 1. Capability Matrix

| Harness | Local Install Path | Starter Repo Map (Turn 0) | Output & Read Trimming | Local Proxy (`terse intercept`) | MCP Recovery | Verification Status |
|---|---|---|---|---|---|---|
| **Antigravity (`agy`)** | `.agents/plugins/terse/` | Yes (debounced per session) | Yes (command logs & reads with `blob:` backup) | Not available (managed backend URL) | `mcp_config.json` (stdio) | **Live verified** on `agy 1.5.29` |
| **OpenCode** | `.opencode/plugins/terse/index.ts` + `opencode.json` | Via `terse intercept` | Bridge hook + `terse intercept` | Full (`/v1/chat/completions`, `/v1/responses`) | `opencode.json` | **Live verified** (`opencode 2.5.1` + 9router, paired runs) |
| **Claude Code** | `.claude/settings.json` | Optional via `terse intercept` (`/v1/messages`) | `PostToolUse` (`Bash`) + proxy | Supported via `ANTHROPIC_BASE_URL` | CLI / manual MCP | **Fixture-verified** (`claude` CLI not installed locally) |
| **Codex** | `.codex/hooks.json` | Optional via `terse intercept` | Observe-only on hooks (no native output overwrite); MCP/CLI/proxy supported | Supported via `OPENAI_BASE_URL` | CLI / manual MCP | **Fixture-verified** (`codex 0.166.0` probed) |

> **Safety rule on prompts:** `SessionStart` system-channel injection stays disabled (`{}`) on every harness. Workspace context never enters `system` or `systemMessage` slots.

---

## 2. Antigravity (`agy` CLI / IDE / 2.0)

### Install

```sh
uv run terse setup --harness agy --workspace /path/to/your-project
# Preview without writing files:
uv run terse install --harness agy --workspace /path/to/your-project --dry-run
```

### What It Does

Once installed, Antigravity loads the project-scoped plugin automatically with no background proxy required:
- Adds a compact `<terse-workspace-context trust="untrusted-data">` repo map on the first turn of each conversation.
- Compacts verbose outputs from `run_command`, `read_file`, `view_file`, and `grep_search` (for supported command logs and repetitive `>= 2 KB` code reads) after saving the exact original bytes under `.terse/blobs/`.
- Exposes bounded stdio MCP tools (`context` and `recover`) so the agent can pull exact redacted lines back on demand.

### Files Created in Your Project

All files stay inside `.agents/plugins/terse/` (leaving `.agents/hooks.json` untouched):
- `plugin.json`: Project-local plugin manifest (`terse`, version `0.1.0-alpha.1`).
- `hooks.json`: Registers `PreInvocation` and `PostToolUse` shell hooks (`TERSE_SNAPSHOT_BLOBS=1 ... python -m terse hook --harness antigravity`).
- `mcp_config.json`: Registers the stdio MCP server `terse`.
- `rules/AGENTS.md` and `skills/terse/SKILL.md`: Scoped instructions telling the agent how to call `recover` on `blob:<sha256>` handles.

### Runtime Toggles

- `TERSE_AGY_GROUNDING=0`: Turn off Turn-0 workspace grounding while keeping tool compaction enabled.
- `TERSE_AGY_POST_TOOL=0`: Switch `PostToolUse` to observe-only (no tool output replacement).

**Technical notes:** `PreInvocation` debounces per `conversationId` and emits strict protojson (`{"injectSteps": [{"userMessage": ...}]}`) when `invocationNum == 0` (including omitted proto3 zero values). `PostToolUse` reads the direct `"result"` payload (falling back across `transcript.jsonl` to `transcript_full.jsonl` when non-truncated), parses `Command exited with code N.` when `error` is empty, and returns `{"overwriteResult": ...}`.

---

## 3. OpenCode

### Install

```sh
uv run terse setup --harness opencode --workspace /path/to/your-project
```

### Files Created in Your Project

- `.opencode/plugins/terse/index.ts`: Thin V1/V2 bridge for `tool.execute.after` / `execute.after` (compacts eligible shell outputs only when enabled and original snapshots are authorized).
- `opencode.json`: Merges only the `mcp.terse` local stdio entry (all unrelated user keys remain intact, with a backup saved under `.terse/backups/`).

### Transport: One-Shot (Default) or Persistent Worker

The bridge accepts these plugin options:

- `transport`: `"oneshot"` (default, unchanged) or `"worker"`.
  - `"oneshot"`: one bounded `python -m terse filter-output` child per tool result.
  - `"worker"`: one persistent `python -m terse worker --workspace ROOT` child per plugin instance, speaking NDJSON v1 over the private pipe. The workspace is bound once at startup; per-message workspace overrides are rejected. One request is in flight at a time with a bounded FIFO (16 jobs / 16 MiB), monotonic IDs per worker generation, a single deadline covering startup and queue wait, and bounded restart backoff.
- `adaptiveRendering`: optional boolean, default `false`. Only the literal boolean `true` enables it; the string `"true"` and other truthy values are ignored, and tool metadata is never consulted. It forwards the private `adaptive` field on the same request path for both plugin generations (V1 and V2) and both transports, including the permitted startup fallback to one-shot.

Transport and renderer are independent opt-ins: selecting the worker transport never enables adaptive rendering, and enabling adaptive rendering never selects a transport. Both still require `enabled: true`, and reductions still require `snapshotOriginal: true`.

Example `opencode.json` entry (V2 plugin format; options are passed through the `plugins` entry object):

```jsonc
{
  "$schema": "https://opencode.ai/config.json",
  "plugins": [
    {
      "package": "./.opencode/plugins/terse",
      "options": {
        "enabled": true,
        "snapshotOriginal": true,
        "transport": "worker",
        "adaptiveRendering": true
      }
    }
  ]
}
```

The installer only owns the bridge file and the `mcp.terse` entry: manual plugin options, unrelated keys and backups under `.terse/backups/` survive setup, upgrade and uninstall.

**Bounded worker frames:** the private worker protocol bounds each frame at 8 MiB of encoded UTF-8 JSON (excluding the terminating LF) while the queue may hold 16 MiB in aggregate. The bridge measures the complete serialized envelope - escapes, ID and metadata included - and rejects an oversized job locally before queue admission, timer creation, worker start or pipe writes; it is never retried through one-shot. A malformed frame *from* the worker remains fatal to that generation.

**Rollback:** set `transport` back to `"oneshot"` (or remove it) and `adaptiveRendering` to `false` (or remove it), then reload OpenCode. For V2 the setup teardown shuts the worker down; for V1 the worker exits on idle timeout or stdin EOF and never keeps the host process alive. A crashed worker is reaped and replaced on a later request; an in-flight operation is never replayed.

### Run With the Local Proxy

For full end-to-end token savings (`~52-53%` measured in paired runs), run `terse intercept` in Terminal 1 and configure your project provider's `baseURL` to `http://127.0.0.1:8765/v1` before running OpenCode in Terminal 2:

```sh
# Terminal 1: start the loopback proxy
uv run terse intercept --workspace /path/to/your-project \
  --upstream https://your-upstream-provider/v1/chat/completions \
  --profile balanced \
  --record .terse/intercept.jsonl

# Check measured savings after a session:
uv run terse stats --workspace /path/to/your-project
```

---

## 4. Claude Code & Codex

Both support project-scoped installation (`terse install --harness claude-code` or `--harness codex`) with backup-backed manifests:
- **Claude Code:** `.claude/settings.json` attaches `PostToolUse` (`updatedToolOutput`) on `Bash` and observes `SessionStart`. You can also route traffic through `terse intercept --protocol anthropic_messages` using `ANTHROPIC_BASE_URL=http://127.0.0.1:8765`.
- **Codex:** `.codex/hooks.json` registers observe-only hooks because Codex parses hook output without supporting native tool replacement. Use the MCP tools (`terse mcp`), CLI (`terse context` / `terse recover`), or route `OPENAI_BASE_URL` through `terse intercept`.

---

## 5. Clean Uninstall

Every install writes an ownership manifest (`.terse/install-manifest-<harness>.json`) and backs up modified configs under `.terse/backups/`. Uninstall cleanly removes only Terse-owned entries:

```sh
uv run terse uninstall --harness agy --workspace /path/to/your-project
uv run terse uninstall --harness opencode --workspace /path/to/your-project
```

Terse refuses to overwrite or delete files edited manually by the user unless `--force` is passed during install.
