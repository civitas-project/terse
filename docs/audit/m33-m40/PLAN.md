# M33-M40 execution plan (frozen before editing)

**Decision:** whether the candidate tree `8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38` plus the M33-M40
local diff can be qualified for the offline transport/renderer/recovery scope, and whether the
storage, accounting, evaluator and qualification defects identified at that revision have been
repaired without weakening any invariant.

**Consumer:** the release decision for the four offline configurations (oneshot/legacy,
oneshot/adaptive, worker/legacy, worker/adaptive). A default change is **not** authorised.

**Cost of a false acceptance:** user data outside a database's ownership can be deleted; a broken
evaluator can promote a configuration on contradictory evidence; a wrong accounting total can
misstate provider cost. Any demonstrated mandatory violation is FAIL and blocks promotion.

## Identity

| Item | Value |
|---|---|
| Baseline / target SHA | `8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38` (`m25-m32-audit`) |
| Kit | `/tmp/opencode/m33-m40` (LOCK.sha256 verified) |
| Evidence directory | `/tmp/opencode/m33-m40/out` (outside both trees) |
| Worktree | `/tmp/opencode/m33-m40/worktree` (isolated, detached at target SHA) |
| SES | AUD v0.1.0 at `de4bcf4d6df45623409b73aeb17b6d5a9a0a0127` (bundled copy) |
| Environments | Python 3.12/3.13/3.14, Node 24.24.0-compatible, Bun 1.4.5 |

## Amendments (after the inventory hash was frozen)

1. **Worktree relocation.** The isolated worktree was first created at
   `/tmp/opencode/m33-m40/worktree`. Host-sandbox tests failed there because the sandbox's
   `--tmpfs /tmp` shadowed the virtualenv bind (the project itself was fine in its normal path).
   The worktree was recreated at `/home/da578/Documents/Projects/Python/terse-m33-m40` at the same
   pinned SHA. No source, case or expectation changed; the inventory hash above remains the one
   frozen before candidate observations.

2. **Benchmark replay.** The first completed 30-pair run was followed by a test-only move (one
   test function between two test modules, to preserve the historical 31-function count in
   `test_benchmark_qualification.py`). Because the candidate digest covers tests, that run was
   discarded and repeated on the frozen tree; no production file changed.

## Trust assumptions

- The kit files match `LOCK.sha256`; `verify.py` and the baseline rows are trusted inputs.
- The local git object store is trusted to resolve revisions; no network is used.
- The host runtimes (uv, Node, Bun, bwrap/opencode/agy when present) are trusted tools; their
  absence makes a check UNPROVEN, never a pass.
- The author of the fix and of the regression tests is the same agent: this is **self-review**,
  not independent human review.

## Supported configurations

V1/V2 hook surfaces x oneshot/worker transport x legacy/adaptive renderer, plus the default
one-shot/legacy configuration. Unsupported: live provider evaluation, task-quality claims,
platforms without `dir_fd`/`O_NOFOLLOW` containment.

## Explicit exclusions

- Paid/live model calls (`TERSE_LIVE_EVAL` unset for every command).
- Task quality and provider cost/savings (no live run).
- Publication, release, default promotion, global user configuration changes, pushes.
- Independent human review (no distinct reviewer available).

## Budgets

- No live spend. Offline CPU/wall time bounded by the M39 command list.
- Full benchmark: one `--pairs 30` run after the last code change; `--quick` only for smoke.
- Test additions are focused; the historical 105 obligations keep their exact meaning.

## Expected-case inventory

Every expectation below is derived from the brief/SES contract, not from the current
implementation. `inventory.json` is the machine-readable copy; its hash is recorded in
`inventory.sha256` before any candidate observation was collected.

### M34 storage ownership

| ID | Case | Expected |
|---|---|---|
| STO-01 | custom-store-owns-only-A | A's blob and `a.db` removed; `b.db`, B's blob and an unrelated file kept |
| STO-02 | unrelated-file-custom | unrelated file inside the custom database parent survives `clear_all` |
| STO-03 | custom-expiry-isolation | `purge_expired` on A never removes B's unexpired blob |
| STO-04 | identical bytes, A/B in both orders | each database keeps its own artifact; only the purged one is removed |
| STO-05 | reopen after cleanup | B's SQLite database stays usable, B's bytes/digest recover exactly |
| STO-06 | interrupted write / concurrent cleanup | no unowned deletion; pending cleanup remains visible |
| STO-07 | legacy shared layout | existing references recover; ambiguous shared bytes are never deleted |
| STO-08 | default store | existing default purge/reindex behaviour unchanged |

### M35 accounting and completion

| ID | Case | Expected |
|---|---|---|
| ACC-01 | provider-total 200 over disjoint components 170 | authoritative total 200, no double count |
| ACC-02 | snapshot-paired repeated 100-token attempt | delta 0, not -100 |
| ACC-03 | zero-snapshot-0 (unknown then explicit 0) | measured 0 |
| ACC-04 | zero-snapshot-1 (explicit 0 then unknown) | measured 0 |
| ACC-05 | stream-incomplete (earlier success, terminal incomplete) | completed false |
| ACC-06 | unknown with no measurement | stays unknown (None), never 0 |
| ACC-07 | chargeable retry with distinct attempt identity | counted separately, including failure |
| ACC-08 | partial coverage | full total undefined; correctness still graded |
| ACC-09 | missing cost | correctness delta remains -1 |
| ACC-10 | disjoint 170 / subset 120 | 170 / 120 |
| ACC-11 | conflicting observations for one identity | explicit reason, not a silent merge |

### M36 visible source correctness

| ID | Case | Expected |
|---|---|---|
| SRC-01 | swapped-source (helper bodies exchanged) | rejected |
| SRC-02 | equal-token swap | rejected |
| SRC-03 | repeated names in different scopes | rejected when ownership moves |
| SRC-04 | reordered blocks | rejected |
| SRC-05 | altered indentation | rejected |
| SRC-06 | missing evidence | UNPROVEN, not pass |
| SRC-07 | correct original paired with wrong visible text | rejected |
| SRC-08 | valid unchanged control | accepted |
| SRC-09 | valid reduced control | accepted |
| SRC-10 | numeric JSON and table association controls | stay green |

### M37 qualification

| ID | Case | Expected |
|---|---|---|
| QAL-01 | partial-recovery (1 checked for 32 transforms) | rejected, path named |
| QAL-02 | five-vs-one (1 recovery for 5 transforms) | rejected |
| QAL-03 | fractional-recovery | rejected: counts are nonnegative integers |
| QAL-04 | no-successes (0 success, 0 error, 32 requests) | rejected: outcomes do not reconcile |
| QAL-05 | missing-visibility (fields absent/None) | rejected: explicit verdicts required |
| QAL-06 | missing-probe (0 probes) | rejected: planned probe coverage required |
| QAL-07 | missing-latency (p95 absent) | structured insufficient evidence, no crash |
| QAL-08 | wrong-id (terse_head all zeros) | rejected by external revision validation |
| QAL-09 | no-seed | rejected by external plan validation |
| QAL-10 | original saved report | still qualified (combined control) |
| QAL-11 | unexpected transform | rejected |
| QAL-12 | mismatched table body | rejected |
| QAL-13 | missing V1 hook | rejected |
| QAL-14 | zero renderer trials | rejected |
| QAL-15 | failed transform | rejected |
| QAL-16 | hook visibility failure | rejected |
| QAL-17 | explicit stale digest | rejected |
| QAL-18 | authenticated historical replay | original control qualifies in historical scope only |
| QAL-19 | fresh candidate provenance | required for a current decision |
| QAL-20 | one-field mutations after serialization | each rejected for its intended reason |

### M38 audit trail and checker

| ID | Case | Expected |
|---|---|---|
| AUD-01 | obligations copy | 105 rows, same order/ids, only two dependants changed |
| AUD-02 | supplemental pass-through identity | directly proven |
| AUD-03 | supplemental prior-version recovery | directly proven after intervening edits |
| AUD-04 | fabricated PASS | checker rejects |
| AUD-05 | removed obligation | checker rejects |
| AUD-06 | duplicate evidence/ID | checker rejects |
| AUD-07 | swapped evidence | checker rejects |
| AUD-08 | stale hash | checker rejects |
| AUD-09 | contradictory outcomes | checker rejects |
| AUD-10 | dangling edge | checker rejects |
| AUD-11 | transitive invalidation | dependent evidence invalidated |
| AUD-12 | supplemental cases included | checker covers them |

### M39/M40

Full command list from the brief, each logged separately; the verifier requires 51 Python and
8 Node passes. Performance decisions need >= 30 matched pairs per comparison with the M40
thresholds. A missing runtime is UNPROVEN, never a pass.
