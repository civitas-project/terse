# ADR-0003: Multi-Surface Harness Integration and Bounded Loopback Proxy

- **Status:** Accepted (`2026-12-12`)
- **Owner:** Dzulkifli Anwar (`@dzul-x64`)

## Context

Coding harnesses vary widely in extensibility: tools like OpenCode and Claude Code allow routing model traffic via a custom `baseURL` (`terse intercept`), whereas managed CLI/IDE harnesses like Antigravity (`agy`) talk directly to backend APIs and expose only lifecycle hooks, plugins, and MCP servers.

## Decision

1. **Support Dual Integration Surfaces:**
   - **Wire Interception (`terse intercept`)** for harnesses with configurable model `baseURL` (`/v1/chat/completions`, `/v1/responses`, `/v1/messages`), enabling multi-turn dedup, pre-edit supersession, KV-cache-watermark epoch compaction, unused-tool pruning, and optional system/cache-control optimizations.
   - **Native Plugin / Hooks + MCP (`terse setup` / `terse install`)** for harnesses without custom `baseURL` routing (Antigravity `agy` `PreInvocation` + `PostToolUse` `overwriteResult`, OpenCode TS bridge, Claude Code `PostToolUse`).
2. **Loopback-Only, Explicit Upstream, Bounded Admission:** `terse intercept` binds only to loopback hosts (`127.0.0.1`, `::1`, `localhost`), forwards exclusively to one declared `--upstream` without redirects or ambient proxy inheritance, bounds request/response payload sizes and active concurrency (`max_concurrent_requests`, returning HTTP `503` when overloaded), and propagates `x-request-id` correlation via `ContextVar`.
3. **Zero Content/Credential Telemetry:** Structured proxy logs (`InterceptionMeasurement` `schema_version: 1`) record byte counts, estimated tokens, timing spans, and provider-reported usage only (never prompts, tool outputs, or HTTP authorization headers).

## Consequences

- Users on custom-endpoint harnesses realize full wire-level compaction (`~52-53%` measured savings on OpenCode + `9router`), while `agy` users gain portable Turn-0 grounding, output compaction, and MCP recovery without proxy configuration (`~9-12%` savings on short pilot tasks where native prefixes remain unpruned upstream).
