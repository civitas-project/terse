# Contributing to Terse

Thank you for your interest in **Terse**. This guide covers local setup, required checks, commit conventions, and repository documentation governance.

## Prerequisites

- **OS:** POSIX environment (Linux or macOS; Windows is unsupported due to `dir_fd` / `O_NOFOLLOW` containment primitives)
- **Python:** `>= 3.12` (tested on `3.12`, `3.13`, `3.14`)
- **uv:** `>= 0.6` ([pyproject.toml](pyproject.toml))
- **Bun:** `1.4.5` (required only for running the OpenCode TypeScript bridge tests in `tests/test_opencode_bridge.py`)

## Contribution Flow

1. Fork or clone the repository and install locked dependencies with `uv sync --locked`.
2. Create a topic branch for your fix or feature, keeping `src/terse/core/` 100% pure Python stdlib.
3. Add or update unit tests for any new protocol, filter, or harness behavior, and keep affected docs in sync.
4. Run the verification suite below before opening a pull request.

## Authoritative Verification Checks

The authoritative CI check suite is defined in [.github/workflows/verify.yml](.github/workflows/verify.yml). Run these locally before opening a pull request:

```sh
uv lock --check
uv sync --locked
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src/terse
uv run pytest tests/test_opencode_bridge.py -v
uv run pytest --cov=terse --cov-branch --cov-report=term-missing -q
uv run pip-audit
uv build
```

Notes on test lanes:
- Host-sandbox and live-CLI tests (`tests/test_sandbox_isolation.py`, `tests/test_sandbox_runtime.py`, `tests/test_interceptor_harness_config.py`, and `agy plugin validate --strict` in `tests/test_antigravity_and_polish.py`) require `bwrap`, `opencode`, and/or `agy` installed on the host. When absent on CI runners, those checks skip and must not be interpreted as host-sandbox verification.
- Never run live paid benchmarks (`TERSE_LIVE_EVAL=1`) in automated checks without explicit operator authorization.

## Submission & Review Guidelines

- Keep `src/terse/core/` **pure Python standard library only** (enforced by [tests/test_import_boundary.py](tests/test_import_boundary.py) and [ADR-0001](docs/adr/0001-pure-stdlib-core-and-layer-boundaries.md)).
- Follow **Conventional Commits** (`feat:`, `fix:`, `docs:`, `chore:`, `refactor:`, `test:`) with SemVer tags (`vX.Y.Z-alpha.N`, mapped to PEP 440 `X.Y.ZaN` in `pyproject.toml`).
- Include tests for bug fixes or new protocol/harness behavior and update affected docs in the same change.
- Review policy: PRs are reviewed by the maintainer (`@dzul-x64`) against correctness, security/authority isolation invariants ([ARCHITECTURE.md](docs/ARCHITECTURE.md)), and the verification checks above.

## Documentation Adoption Record (RDS)

Terse adopts the [Software Engineering Standard RDS](https://github.com/dzul-x64/software-engineering-standard/tree/main/repository-documentation-standard):

| Document | Status | Rationale |
|---|---|---|
| `README.md`, `LICENSE`, `SECURITY.md`, `CHANGELOG.md`, `CONTRIBUTING.md`, `AGENTS.md`, `docs/ARCHITECTURE.md` | **Adopted** | Core orientation, legal terms, private security route, alpha changelog, contributor workflow, agent bounds, and system boundaries. |
| `CODE_OF_CONDUCT.md` | **N/A (pre-launch solo alpha)** | Will be added with a monitored enforcement route before inviting broader community participation/forums. |
| `SUPPORT.md` | **N/A (no dedicated support SLA)** | No monitored ongoing support channel declared during initial alpha. |
| `GOVERNANCE.md` | **N/A (single maintainer)** | Single owner (`@dzul-x64`); multi-maintainer governance is not yet applicable. |
| `.github/ISSUE_TEMPLATE/`, `.github/pull_request_template.md` | **N/A (solo initial alpha)** | Deferred until external issue/PR volume reveals recurring missing context. |
