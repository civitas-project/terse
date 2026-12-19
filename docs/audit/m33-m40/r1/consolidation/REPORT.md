# TERSE M33–M40 Consolidation Report

- **Repository / Branch:** `/tmp/terse-m33-m40` (`m33-m40-audit`)
- **START / Anchor Commit:** `6e7a9dd8e937b7666ca2f1f377af5d46593822c6` (`6e7a9dd`)
- **Packet Definitions:** `70996a2a4a69494cd72656b23653c9ffa885027e` (`70996a2`)
- **Candidate Identity:** `6e7a9dd8e937b7666ca2f1f377af5d46593822c6` + uncommitted working-tree changes across Packets A–D
- **Release Status:** **HOLD**

## Assignment Mapping & Packet Outcomes (Packets A–D)

```text
CODE=6e7a9dd | PACKETS=70996a2 | FROZEN=138+10+15
A = concurrent default purge and sibling write on Python 3.14
B = independent provenance for reused evidence (R1)
C = real CLI verdict and exact assertions (V1)
D = guard clauses and corrected report (G1)
```

- **Packet A — Concurrent default purge and sibling write on Python 3.14 (`src/terse/storage.py`):**
  - **Change / Status:** Updated shared-root lifecycle handling in `src/terse/storage.py` to prevent concurrent default purge from removing a shared parent directory while a sibling writer holds or uses it.
  - **Evidence:** Focused storage/purge tests (`tests/test_r1_purge_ownership.py`, `tests/test_storage_ownership.py`, `tests/test_residual_d02.py`) and Python 3.14 verification.
- **Packet B — Independent provenance for reused evidence (R1) (`benchmarks/worker_paired.py`, `tests/test_benchmark_policy.py`):**
  - **Change / Status:** Updated R1 reuse provenance resolution/verification in `benchmarks/worker_paired.py` and repaired positive/mutated-source tests in `tests/test_benchmark_policy.py` so reused cells are validated against an independent trusted boundary rather than self-attestation.
  - **Evidence:** `tests/test_benchmark_policy.py` (`reuse` tests).
- **Packet C — Real CLI verdict and exact assertions (V1) (`tests/test_benchmark_policy.py`):**
  - **Change / Status:** Updated `tests/test_benchmark_policy.py` CLI qualification positive and negative controls to exercise real `main`, `qualification`, `_qualify_v3`, and `verdict_exit_code`, asserting `rc == 0` and `status == "qualified"` for the positive control and `rc == 1` with exact evaluator reasons for negative controls.
  - **Evidence:** `tests/test_benchmark_policy.py` (`cli_qualify` tests).
- **Packet D — Guard clauses and corrected report (G1) (`benchmarks/worker_paired.py`, `docs/audit/m33-m40/r1/consolidation/REPORT.md`):**
  - **Change / Status:** Replaced the nested negative branch `if not is_minimal_terminal:` in `_parse_resume_state` (`benchmarks/worker_paired.py`) with a positive early-return guard `if is_minimal_terminal: return result`, building the result tuple once and checking `ledger_errors` at top level. Replaced obsolete packet mapping in `REPORT.md`.
  - **Evidence:** Focused `pytest`, `ruff check`, `ruff format --check`, and `mypy --strict` runs on the integrated candidate.

## Changed Paths

- `src/terse/storage.py`
- `benchmarks/worker_paired.py`
- `tests/test_benchmark_policy.py`
- `docs/audit/m33-m40/r1/consolidation/REPORT.md`

## Guard Decisions & Necessary Nesting

- **`benchmarks/worker_paired.py` (`_parse_resume_state`):**
  - Early-return positive guard `if is_minimal_terminal: return result` removes the nested negative branch while preserving prior counter/consistency validation, absent-`resume` guarding in `_collect_sequential`, and top-level ledger validation for non-terminal checkpoints.
- **`src/terse/storage.py`:**
  - Descriptor-closing `try ... finally` blocks and dirfd-relative ownership checks remain nested where required to guarantee descriptor cleanup on every exit and SQLite transaction boundaries.

## Focused Verification

- `uv run --locked --project /tmp/terse-m33-m40 pytest -q /tmp/terse-m33-m40/tests/test_benchmark_policy.py` — 59 passed
- `uv run --locked --project /tmp/terse-m33-m40 ruff check /tmp/terse-m33-m40` — All checks passed
- `uv run --locked --project /tmp/terse-m33-m40 ruff format --check /tmp/terse-m33-m40` — 137 files already formatted
- `uv run --locked --project /tmp/terse-m33-m40 mypy --strict /tmp/terse-m33-m40/src/terse` — Success: no issues found in 23 source files

## Historical / Anchor Evidence (Not Candidate Proof)

- Anchor `6e7a9dd` baseline frozen suite: `138/138 + 10/10 + 15/15 = 163/163` (historical anchor evidence only; does not substitute for post-edit candidate verification).
- Prior `0bb20b32b464187089f4465339838415d8725b8c` / `/tmp/terse_036d6fb_pkg` report and packet numbering are historical only.

## Remaining Blockers & Release HOLD

- Full integrated candidate verification (frozen verifier `138+10+15`, Python 3.12/3.13/3.14 full test suites, `guards.py`, `uv build`, and CI equivalents) is pending final orchestrator verification.
- Release remains on **HOLD** pending operator decision.
