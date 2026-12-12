# ADR-0002: Authority Isolation and Lossless Recoverable Reduction

- **Status:** Accepted (`2026-12-12`)
- **Owner:** Dzulkifli Anwar (`@dzul-x64`)

## Context

Injecting repository snippets into system prompts grants untrusted workspace text elevated instruction authority. Separately, discarding verbose command output or file bodies without durable byte-exact snapshots risks silent data loss when an agent needs exact lines or error diagnostics.

## Decision

1. **Non-System Grounding Only:** Turn-0 workspace grounding is wrapped in `<terse-workspace-context trust="untrusted-data">` and injected only through user-role content (`PreInvocation` `userMessage` on Antigravity; Turn-0 user slot on the HTTP proxy). `SessionStart` system-channel injection remains unconditionally disabled (`{}`) on all harnesses, and checkpoint/handoff restoration happens only via explicit CLI/MCP calls.
2. **Retention Verified Before Reduction:** No tool output filter, read fold, or epoch compaction emits a reduced payload with `blob:<sha256>` unless the exact original UTF-8 bytes are first stored and verified recoverable from `<workspace>/.terse/blobs/` (`snapshot_blobs=True` + explicit `recover_ref` verification).
3. **Fail-Open Native Passthrough:** Any missing snapshot, unknown format, sensitive-material match (`looks_sensitive`), authorization denial, or recovery verification mismatch passes original bytes through unmodified.
4. **POSIX Containment:** Workspace persistence enforces `dir_fd` + `O_NOFOLLOW` descriptor walks inside `.terse/` and rejects symlinks, `.git/`, and secret patterns (`.env*`, private keys, credential files).

## Consequences

- Workspace files can never inject system-level instructions, and agents can always retrieve exact redacted slices via `terse recover` or MCP `recover(ref=..., line_start=..., line_end=..., pattern=...)`.
- Windows is intentionally unsupported until equivalent OS-enforced symlink-safe handle traversal is added.
