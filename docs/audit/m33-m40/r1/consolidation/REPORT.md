# TERSE M33–M40 Final Consolidation Report

- **Repository / Branch:** `/tmp/terse-m33-m40` (`m33-m40-audit`)
- **Anchor Commit:** `0bb20b32b464187089f4465339838415d8725b8c`
- **Release Status:** **HOLD**

## Consolidation Summary (S1–G1)

- **Storage Ownership & Containment (`src/terse/storage.py`, `tests/test_storage_ownership.py`):** Consolidated storage ownership checks and associated unit tests.
- **Benchmark Policy & CLI Qualification (`benchmarks/worker_paired.py`, `tests/test_benchmark_policy.py`):**
  - Enforced external `--authorization` validation for `plan`/`qualify` modes (`owner`, `scope`, `candidate_revision == HEAD`, `allowed_policy_sha256`, and exact `caps == cost_caps`).
  - Wired `tests/test_benchmark_policy.py` positive and negative CLI qualify controls (`test_cli_qualify_positive_control_returns_zero` and `test_cli_qualify_negative_controls_return_nonzero[...]`) to pass valid synthetic `--authorization` JSON files and exercise `verdict_exit_code` and `configurations.combined.status`.
- **Replay Script (`docs/audit/m33-m40/replay.sh`):** Updated the default `worker_plan` invocation to omit the rejected archived policy (`--mode plan --json`).

## Guard-Clause Review

- `benchmarks/worker_paired.py`: Policy authorization checks fail closed when `--authorization` is missing, malformed, mismatched on `owner`/`scope`/`candidate_revision`/`allowed_policy_sha256`/`caps`, or when `bun` is unavailable.
- `verdict_exit_code`: Returns `0` only when `combined` is `qualified` and `1` otherwise.

## Release HOLD

Release remains on **HOLD** pending full replay/qualification under an explicit operator authorization decision and live environment verification.
