# TERSE M33–M40 Final Consolidation Report

- **Repository / Branch:** `/tmp/terse-m33-m40` (`m33-m40-audit`)
- **Candidate Commit:** `70996a2` (with Packet D G1 guard-clause refactorings)
- **Anchor Commit:** `0bb20b32b464187089f4465339838415d8725b8c`
- **Release Status:** **HOLD**

## Consolidation Summary (Packets A–D)

- **Packet A — Storage Ownership & Containment (`src/terse/storage.py`, `tests/test_storage_ownership.py`):** Consolidated storage ownership checks (`_owned_blob_identities`, `_is_owned_blob_file`), v3 ownership migration, `allow_repair` for known blobs, and associated unit tests.
- **Packet B — Benchmark Policy & CLI Qualification (`benchmarks/worker_paired.py`, `tests/test_benchmark_policy.py`):**
  - Enforced external `--authorization` validation for `plan`/`qualify` modes (`owner`, `scope`, `candidate_revision == HEAD`, `allowed_policy_sha256`, and exact `caps == cost_caps`).
  - Wired `tests/test_benchmark_policy.py` positive and negative CLI qualify controls (`test_cli_qualify_positive_control_returns_zero` and `test_cli_qualify_negative_controls_return_nonzero[...]`) to pass valid synthetic `--authorization` JSON files and exercise `verdict_exit_code` and `configurations.combined.status`.
  - Updated `docs/audit/m33-m40/replay.sh` default `worker_plan` invocation to omit the rejected archived policy (`--mode plan --json`).
- **Packet C — M33–M40 Resume, Runtime Version, Attempt Settlement, and Reuse (`70996a2`):**
  - Repaired resume checkpoint validation, runtime version handling, unconditional attempt settlement (`_settle_arm_attempt`), and reused-cell verification.
- **Packet D — G1 Guard-Clause & Nesting Review (`benchmarks/worker_paired.py`, `src/terse/storage.py`):**
  - Extracted `_parse_attempts_budget` from `_budget_problems` to reject malformed attempt containers early while retaining independent per-attempt errors.
  - Extracted `_resolve_reused_cell` from `_qualify_problems` to keep local workload/cell analysis flat.
  - Extracted `_parse_resume_state` to separate resume checkpoint validation and terminal zero-work detection from `_run_qualify` orchestration.
  - Verified `_policy_file` compatibility/authorization validation is flat with fail-closed early returns and no CLI authority bypass.
  - Verified `_settle_arm_attempt` preserves unconditional cleanup and accounting.

## Guard Decisions & Necessary Nesting

- **Evidence Reviewed:** `/tmp/terse_036d6fb_pkg/evidence/guards.jsonl`
- **`benchmarks/worker_paired.py`:**
  - Policy authorization checks fail closed when `--authorization` is missing, malformed, mismatched on `owner`/`scope`/`candidate_revision`/`allowed_policy_sha256`/`caps`, or when `bun` is unavailable.
  - `verdict_exit_code` returns `0` only when `combined` is `qualified` and `1` otherwise.
- **`src/terse/storage.py` (Necessary Nesting):**
  - Blob write path (~1004): `try` -> `if st is not None:` -> `if ...` is retained because `sub_fd` must be closed in `finally`, and `st is not None` gates existing-blob digest/identity verification before falling through to temp-file creation.
  - Pending blob reclamation (~1461): `try` -> `with self._connect()` -> `try` -> `if st is not None:` -> `if not self._is_owned_blob_file(...)` is retained to preserve `sub_fd` closure in `finally`, SQLite transaction rollback/commit boundaries, and dirfd-relative unlink safety.

## Verification

- `uv run --offline --locked --project /tmp/terse-m33-m40 pytest -q /tmp/terse-m33-m40/tests/test_benchmark_policy.py` — 59 passed
- `uv run --offline --locked --project /tmp/terse-m33-m40 ruff check /tmp/terse-m33-m40` — All checks passed
- `uv run --offline --locked --project /tmp/terse-m33-m40 ruff format --check /tmp/terse-m33-m40` — 136 files already formatted
- `uv run --offline --locked --project /tmp/terse-m33-m40 mypy --strict /tmp/terse-m33-m40/src/terse` — Success: no issues found in 23 source files

## Unresolved Limitations & Release HOLD

Release remains on **HOLD** pending full replay/qualification under an explicit operator authorization decision and live environment verification.
