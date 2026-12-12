# Security Policy

## Scope

This policy covers the **Terse** codebase (`src/terse/`, `bridges/opencode/index.ts`), including:
- Local workspace discovery, indexing, and SQLite/blob containment (`.terse/`)
- Project-scoped harness installers and lifecycle hooks (`agy`, OpenCode, Claude Code, Codex)
- Stdio MCP server (`terse mcp`)
- Loopback HTTP request interceptor (`terse intercept`)

**Policy owner:** Dzulkifli Anwar (`@dzul-x64`)

## Supported Versions

| Version | Supported | Notes |
|---|---|---|
| `0.1.0-alpha.1` (`0.1.0a1`) | Yes | Initial alpha release (POSIX Linux/macOS) |

## Reporting a Vulnerability

**Do not open public issues for suspected security vulnerabilities.**

Please report security issues privately using one of these monitored channels:
1. **GitHub Private Vulnerability Reporting:** [Open a private security advisory](https://github.com/dzul-x64/terse/security/advisories/new)
2. **Private Email:** `dzulkiflianwar2@gmail.com`

### What to Include
- Terse version (`terse --version`), Python version, OS, and target harness (if applicable)
- Minimal reproduction steps and expected vs actual behavior
- **Redacted** logs or configs only (strip API keys, auth headers, private source code, and `.env` values)

## Handling & Compromised Release Response

1. Acknowledgement and initial triage within 7 days; reproducible reports move to patch development.
2. Verified vulnerabilities receive a coordinated fix release and security advisory notice in `CHANGELOG.md` and GitHub Security Advisories.
3. For a compromised package or release artifact:
   - Affected distribution releases are immediately **yanked** from PyPI (noting yanking prevents new installs but does not remove existing installations).
   - Affected release credentials / Trusted Publisher configurations are rotated or audited.
   - A clean replacement release and public security advisory are published notifying affected users to upgrade and re-verify checksums.
