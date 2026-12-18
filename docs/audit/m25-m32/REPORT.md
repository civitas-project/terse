# TERSE M25-M32 audit decision report

**Baseline:** `a678c02` (tree `27358a1c…`), audited on branch `m25-m32-audit`.
**Measured candidate:** HEAD `a678c02` plus the audit diff; the 30-pair benchmark started at `diff_digest 1efc5bd0…` and later changes are documentation and test additions only.
**Obligations:** `105` frozen records in `obligations.jsonl` (expected outcomes fixed before any check ran). Sanitized 30-pair evidence: `results/worker_paired-30pairs.json`.

## 1. Decision

The four offline configurations - **worker with legacy, adaptive on one-shot, adaptive on worker, combined** - are **PASS/qualified** for the offline transport, renderer and recovery scope, with no gate reasons. **Live-evaluation readiness is UNPROVEN and strict live mode is refused** because the OpenCode standalone command exposes no hard per-call token cap; a configured maximum is a soft threshold, not a spending guarantee. **Task quality and provider cost/savings are UNPROVEN**: no paid model call was made. Defaults are unchanged (one-shot transport, legacy rendering); rollback is `terse uninstall` or unsetting `transport`/`adaptiveRendering`.

## 2. Domain matrix

| ID | Domain | Disposition | Evidence IDs | Material counterexample / repair |
|---|---|---|---|---|
| D01 | Information integrity | PASS | AUD-D01-01…06 | Correct blob with corrupted visible number now fails; missing visible text is UNPROVEN; failure name/cause must survive; fake input markers are not transform markers. |
| D02 | Identity | PASS | AUD-D02-01…05 | Swapped owners, cross-workspace refs, disjoint reads with intervening edits, incomplete metadata, dotfiles (new test) all covered. |
| D03 | Recovery | PASS | AUD-D03-01…04 | Swapped handles rejected; absent/ambiguous markers fail closed; shared blobs keep one verdict per request. |
| D04 | Serialisation | PASS | AUD-D04-01…06 | Typed literal tokens; split UTF-8; depth bound; exact 8 MiB frame boundary. |
| D05 | Context optimisation | PASS | AUD-D05-01…05 | 40-file context keeps every ref and body, now with row/body association; no adaptive byte growth. |
| D06 | IPC | PASS | AUD-D06-01…06 | Oversized isolation, saturation fallback, crash/restart without replay, deadline, backpressure, teardown. |
| D07 | Storage | PASS | AUD-D07-01…05 | Atomic publication, concurrency, purge/reindex, relocation, confined cleanup. |
| D08 | Accounting | PASS | AUD-D08-01…12 | Disjoint `170` / subset `120`, total-only, measured zero, unknown ≠ zero, conflicting counters rejected, retries billed once, partial coverage keeps cost undefined. |
| D09 | Evaluation | PASS | AUD-D09-01…09 | Independent typed oracle rejects `-0`/`0`, `1`/`true`, `1.20E+003`/`1200`, prefixed strings, cross-record attribution, duplicate rows; positive control accepted. |
| D10 | Qualification | PASS | AUD-D10-01…16 | One-field mutations always reject through the real gate; two faults keep both reasons; V1 and V2 hook runs required; digest and body association checked. |
| D11 | Resources | PASS | AUD-D11-01…10 | Invalid limits refused, exact cap admitted, one-token cap never dispatches a 100-token mock, timeout stops later dispatch, shared ledger and monotonic deadline, model conflict rejected, strict spend refused when unenforceable. |
| D12 | Security and privacy | PASS | AUD-D12-01…05 | No credential patterns in artifacts; containment and authority isolation suites green; visible text is transient and never persisted. |
| D13 | Compatibility | PASS | AUD-D13-01…05 | Real Bun bridge for V2 **and** V1 `tool.execute.after`; proxy JSON/SSE, CLI and MCP suites green; mocked harness surfaces are labelled. |
| D14 | Performance | PASS | AUD-D14-01…06 | 30 matched pairs: warm p50 improved on every workload; p95 within 1.25x; fallback within 0.05; sustained 1 start and 2,864 KiB growth. |
| D15 | Delivery | PASS | AUD-D15-01…05 | Wheel installed in a clean venv outside the tree: install → transform → exact recovery → uninstall; packaged bridge unchanged from the previously verified build. |

No domain is excluded. `NOT_APPLICABLE` was not used.

## 3. Findings and repairs

| Finding | Repair | Regression |
|---|---|---|
| Verifier accepted missing visible text as success; harness never collected it. | Harness transfers `visibleText` transiently (popped before reporting); absence is UNPROVEN. | `tests/test_worker_records.py` |
| JSON meaning used Python/Decimal equality, conflating `-0`/`0`, `1`/`true`, `1.20E+003`/`1200`. | Private typed literal decoder with ordered objects, duplicate-key rejection, type-strict comparison. | `tests/test_worker_records.py` |
| Log-fixture meaning accepted a bare `FAILED` (subsequence check). | Content-classified evidence: failure names, assertion details, summary counts; source lines and paths. | `tests/test_worker_records.py` |
| Pass-through meaning compared two harness-produced digests. | Parent recomputes the digest from the original bytes. | `tests/test_worker_records.py` |
| Fake blob strings in the input could be treated as transform markers. | Pre-existing refs separated from new candidates in the runner. | `tests/test_worker_records.py` |
| Only the V2 `execute.after` hook was registered; coverage was inferred from a label. | Hook name parameterized; real V1 `tool.execute.after` run added; gate requires both. | `tests/test_benchmark_qualification.py`, 30-pair report |
| Gate ignored unexpected transforms, negative counts, inconsistent percentiles, unproven visible meaning, unknown arms, stale digests and body association. | Each rule added and mutation-tested one field at a time. | `tests/test_benchmark_qualification.py` |
| Usage counters were summed without validation. | Negative, subset-violating and total-below-components events raise `InvalidUsage`; `full_total` only when complete. | `tests/test_core_evaluation.py` |
| `validate_token_semantics` crashed on impossible provider counters. | It records the violation and returns unverified. | `tests/test_residual_d04.py` |
| Live route had no shared deadline, no budget reservation and no model-conflict check; the sandbox had a fixed 180 s timeout. | Monotonic `Deadline`, `BudgetLedger` reservations/reconciliation, `resolve_model`, remaining time passed to `_run_in_sandbox(timeout=…)`, strict-spend refusal. | `tests/test_adaptive_live_eval.py` |

## 4. Commands and observed counts

`unset TERSE_LIVE_EVAL` for every command. `uv sync --locked` and `uv lock --check` OK; `ruff check` OK; `ruff format --check` OK (119 files); `mypy --strict src/terse` OK (23 files); focused audit suites 46 + 31 + 25 tests green; full suite **978 passed, 0 failed, 0 skipped**; `adaptive_live_eval.py --dry-run --json` OK; `eval_paired.py --compiler-microbench` OK; `worker_paired.py --quick --json` OK; `worker_paired.py --pairs 30 --json` qualified all four configurations; `uv build --wheel` OK; wheel smoke OK; `git diff --check` OK.

## 5. Independence, limitations, residual risk

- **Self-review with independent oracles, not independent human review.** No distinct reviewer was available.
- Oracles are independent of the production reducer, but the test author and the implementer are the same agent.
- Host latency is from one 4-thread machine; absolute numbers are host-specific.
- Exact tokenizer counts and provider usage are unavailable offline; only UTF-8 bytes and explicit `bytes/4` estimates are reported.
- Strict live mode is refused until the agent command can enforce a hard bound; task quality and cost stay UNPROVEN.
- The SES standard files at the pinned revision could not be read (no network); the brief's operational rules were applied.
- Untracked audit sources in the repository root are preserved and were not committed.

**Reopening triggers:** any change to the bridge, worker protocol, renderer, qualification schema or accounting semantics; an authorized live run; a provider command that gains a hard token cap.
