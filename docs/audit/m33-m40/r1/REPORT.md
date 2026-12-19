# R1 report: M33-M40 correction round

> **Status:** the benchmark addendum is applied. There is no universal pair
> count: performance is decided by a sequential policy with a declared error
> budget and stopping rule. Under the R1 allocation the p95 upper rank is
> unreachable within the declared budget, so C6 is **UNPROVEN** and no
> performance PASS is claimed. No default is promoted.

## 1. Decision and identity

- **Decision:** repair F01-F04, reverify the affected classes and issue one
  scoped decision per configuration. No default is promoted and no release is
  authorised.
- **Owner:** Dzulkifli Anwar (`@dzul-x64`). **Mode:** self-review with an
  independent oracle and checker, not an independent human review.
- **R1 anchor (pre-fix control):** `b96aa1af1599d644257ac19230b795d19c6e3a65`.
- **Historical anchor:** `8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38`.
- **Configurations:** `oneshot:legacy`, `oneshot:adaptive`, `worker:legacy`,
  `worker:adaptive`.
- **Oracle:** `m33-m40-oracle-v2` (repaired checker and provenance binding).
- **Environment:** Linux x86_64; Python 3.12.16, replayed on 3.13 and 3.14;
  Node and Bun from the lockfile; offline, `TERSE_LIVE_EVAL` unset.
- **Exclusions:** live provider evaluation, task quality, provider cost and
  savings, and platforms other than the measured one. C7 stays UNPROVEN.
- **Acceptance limits:** warm p50 must improve per workload, p95 ratio at most
  1.25, fallback increase at most 0.05, sustained run of 200 requests, at most
  two process starts and at most 30,000 KiB RSS growth. These are product
  limits; they do not determine a sample count. The sample path is sequential
  with `alpha/(k*(k+1))` spending and explicit cost caps.
- **Input manifest identity:** `r1/inventory.json` (frozen by
  `r1/inventory.sha256`), `r1/obligations.jsonl`, `r1/supplemental.jsonl`.

## 2. Claims

| Claim | Invariant and scope | Failure case | Required method and independent oracle | Evidence | Status |
|---|---|---|---|---|---|
| C1 | Storage ownership: a purge removes only proven state | sibling database or blob deleted | disposable dirs, pre/post inventories, independent digests | `R1-STO-*`, `STO-*` | PASS (offline) |
| C2 | Accounting and completion semantics | provider total recomputed or completion from a nonterminal event | typed UsageEvent fixtures, independent totals | `ACC-*` | PASS (offline) |
| C3 | Visible source correctness | forged or unbound omission accepted | ordered binding against the original lines | `R1-SRC-*`, `SRC-*` | PASS (offline) |
| C4 | Qualification rejects malformed evidence | stale or relabelled provenance accepted | one-field mutations against a trusted context | `R1-PRV-*`, `QAL-*` | PASS (offline) |
| C5 | Audit trail integrity | decision promoted over missing or invalid evidence | independent checker and mutation harness | `R1-DEC-*`, `R1-MAP-*`, `AUD-*`, `SUP-D03-*` | PASS (offline) |
| C6 | Performance thresholds | a fixed count or point summary is promoted | sequential DKW/Hoeffding intervals, independently recomputed from raw blocks | `AUD-D14-*`, `R1-BEN-*` | **UNPROVEN** (p95 rank unreachable within budget; no run started) |
| C7 | Live readiness and provider cost | unproven live behaviour claimed | no authorized live run exists | none | **UNPROVEN** |

### C6 performance policy (no fixed count)

The benchmark addendum supersedes the 30-pair requirement.
`benchmarks/worker_paired.py` now has `--mode plan|smoke|qualify`: a bare
invocation only plans, smoke runs one explicit workload as a nonqualifying
wiring check, and qualification requires an explicit policy and an available
budget. The R1 policy is `r1/benchmark-policy.json`, documented in
`r1/BENCHMARK_POLICY.md`.

- **Method:** every matched block is one look; look `k` spends
  `share/(k*(k+1))`. Latency uses a DKW CDF band at the required quantile with
  one predeclared representative request per independent block; fallback uses
  bounded block differences and a Hoeffding radius. A metric PASSes only when
  the whole interval satisfies its limit, FAILs only when the whole interval
  violates it, and otherwise stays UNPROVEN.
- **R1 allocation:** family-wise `0.05`, split equally over 24 required cells.
- **Stop before spending:** the p95 upper bound is finite only while
  `epsilon < 0.05`; at this allocation that needs about `4,761` blocks per
  cell, above the `120`-block cap. No p95 run is started and C6 stays
  UNPROVEN.
- **Plan artifact:** `r1/evidence/benchmark-plan.json` lists changed paths,
  affected claims and cells, reusable evidence, invalidation reasons, expected
  upper costs, budgets and deferred work. It starts no benchmark subprocess.
- **Smoke artifact:** `r1/evidence/benchmark-smoke.json` is one `short_pass`
  comparison of both transports (`2` measured requests, `0` warmups),
  explicitly nonqualifying. It is a wiring check, not a performance claim.
- **Sustained exposure:** the 200-request run remains a distinct resource
  contract; it was not run because it was not affordable in this round, so its
  obligations stay UNPROVEN.
- The previous fixed-count numbers are not evidence under this policy and are
  not reproduced here. The archived M25-M32 report remains an exact historical
  replay only.

A fixed pair count, including 30, cannot authorize qualification. Both FAIL
and UNPROVEN block promotion. C6 and C7 are UNPROVEN, so every configuration
decision keeps `promotion_allowed: false` and `defaults_changed: false`.

### Cost ledger (planned, measured, reused, skipped, unresolved)

| Path | Requests | Process starts | Wall | Provenance |
|---|---|---|---|---|
| Plan mode | 0 | 0 | not timed | no benchmark subprocess (`benchmark_subprocesses_started: 0`) |
| Smoke, `short_pass` | 2 measured, 0 warmup | 2 | 1.24 s | measured on this tree (`benchmark-smoke.json`) |
| Reused sequential evidence | 0 | 0 | 0 | no prior v3 evidence artifact |
| Qualification campaign | 0 | 0 | 0 | p95 upper rank unreachable; not started |
| Sustained exposure | 0 | 0 | 0 | not affordable; remains UNPROVEN |
| Archived fixed-count path | 7,962 | 4,526 | ~1,666 s | `docs/audit/m25-m32/results/worker_paired-30pairs.json` |

The archived path covered eight workloads, bursts and a sustained run at a
different revision; the smoke covers one workload and one request per arm.
They are not comparable as a runtime speedup.

## 3. Findings, root causes and repairs

### F01 | P0 destructive default purge

- **Reproducer:** default service `A` at `<ws>` and custom service `B` at
  `<ws>/.terse/other.db`; `A.purge_all()` recursively deleted `.terse/`,
  including `other.db` and B's private blob namespace. Confirmed by the R1
  harness (`F01-nested` failed before the fix).
- **Root cause:** `WorkspaceStore.clear_all` treated the parent path as proof
  of ownership and called `_clear_dir_contents` on the whole state directory.
  Expiry and orphan scanning had the same blind spot: they consulted only the
  default database's rows.
- **Repair:** ownership is now decided before deletion, per database.
  - The default purge reads its own `blobs`, `blob_refs` and
    `pending_blob_deletions` under the database write lock, inventories sibling
    databases (recursively, never following symlinks) and unlinks only shards
    that the default proves it owns and no sibling claims. Unreadable siblings
    make shared ownership ambiguous, so shared shards are kept.
  - Other databases, `blobs/db-*` private namespaces, unrelated files and
    unowned legacy shards are never touched. Empty state directories are still
    removed; a non-empty one is kept.
  - Expiry and pending-deletion reclamation consult the same sibling claims, so
    an orphan scan cannot queue a sibling's legacy shard.
  - A custom path that resolves to the default database is the default store,
    not a private namespace. Symlinked databases, shards and namespaces are
    refused explicitly before mutation.
- **Regression tests:** `tests/test_r1_purge_ownership.py` (15 tests) and the
  updated `tests/test_storage_ownership.py`, `tests/test_residual_b06.py`.
- **Residual risk:** a legacy database outside the state directory cannot be
  seen; its shards are treated as ambiguous and kept, never deleted.

### F02 | Visible source evidence

- **Reproducer:** `_meaning_ok('source_snippet', source, visible, [])` accepted
  `FAKE 4 lines omitted arbitrary text`, a bare `[... 4 lines omitted]` and a
  forged in-body marker. Confirmed by `F02-fake`, `F02-empty`, `F02-partial`.
- **Root cause:** the marker grammar used unanchored wildcards and advanced a
  counter by the self-declared count. A bare count was treated as proof.
- **Repair:** only the documented header and the documented
  `... [Lx-Ly: n ... omitted]` forms are recognised, anchored and positioned.
  The range must start at the next expected source line, stay inside the
  source, be ordered and non-overlapping, and the count is recomputed
  independently: span length for `lines`, comment/blank count for
  `comment/blank lines`, def count for `similar functions`. Marker indentation
  must fit the omitted span; a body fold must sit below an already visible
  line. At least one visible anchor must remain, so whole-source omission is
  rejected.
- **Regression tests:** `tests/test_r1_source_evidence.py` (14 tests) and the
  rebinding of `tests/test_source_evidence_contract.py` to a real range marker
  (its behavioural assertion, "a valid reduction is accepted", is preserved).
- **Residual risk:** eligibility for the `similar functions` form is checked
  structurally (def count), not by re-running the family heuristic.

### F03 | Provenance

- **Reproducer:** a report with a valid-looking revision but a bogus
  `diff_digest` or `python` still qualified (`F03-diff_digest`,
  `F03-python`, `F03-terse_head`).
- **Root cause:** `_versions_problems` checked only shape and that the revision
  existed locally. Expected values were effectively taken from the report, and
  a stale digest could only be rejected through an optional parameter the CLI
  never passed.
- **Repair:** `qualification()` now derives a trusted run context from the
  checkout and the running environment (HEAD, canonical digest over the
  declared scope including untracked files, Python, uv, Bun, host, CPU, seed
  and oracle version) and requires every report field to match exactly. The
  context is never read from the report. Missing context blocks qualification.
  `expected_digest` is kept only as a redundant caller check: it can add a
  reason but can never bypass the context. Exact historical replay is
  separate: a registered immutable fixture is identified by the sha256 of its
  whole canonical serialization, and an explicit manifest replay is available
  through `replay_qualification` with a `fixture_id`. Generated audit output is
  excluded from the digest scope, so a run never hashes its own evidence.
- **Regression tests:** `tests/test_r1_provenance.py` (17 collected cases),
  `tests/test_benchmark_qualification.py` (fixture rebound to an independently
  computed context and the stale-digest case rewritten) and
  `tests/test_qualification_contract.py` (the relabelled historical fixture is
  replaced by an independently bound synthetic report; the historical control
  stays as an exact registered replay).
- **Residual risk:** a caller that constructs a false manifest can still replay
  against it; the manifest is documented as trusted input and the fresh path
  never accepts one.

### F04 | Decision integrity and evidence coverage

- **Reproducer:** `check_decisions` accepted a decision with the blocker
  removed, empty claim lists, duplicate claims and an extra configuration
  (`F04-drop`, `F04-empty`, `F04-duplicate`, `F04-omit`, `F04-extra`).
- **Root cause:** the checker validated only the claims that happened to be
  listed. The required configuration set was derived from the submitted file,
  so an extra or empty decision was invisible.
- **Repair:** the checker freezes the four required configurations and the
  claim set C1-C6 plus blocker C7 outside the submitted decisions. Every
  configuration must appear exactly once, with a matching decision id,
  exactly the six claim identities and exactly the C7 blocker. Null, wrongly
  typed, duplicated, unknown or empty identities are rejected. The stored
  verdict is recomputed from the claims, and promotion is refused whenever any
  required claim, including the blocker, is not PASS. Defaults must stay
  false.
  - A new `r1/obligation_map.jsonl` maps all 105 historical obligations to
    current case and evidence identities, or to a justified disposition.
    Missing mappings, foreign keys, stale or invalidated evidence, many-to-many
    mappings without an explanation and unauthorized exclusions are rejected.
- **Regression tests:** `tests/test_r1_decision_integrity.py` (21 tests) and
  the extended `tools/check_mutations.py`.
- **Residual risk:** a disposition is a judgement that the subsystem is
  outside R1; the checker enforces the domain rule but cannot re-audit that
  subsystem.

### Benchmark addendum | Sequential performance policy

- **Superseded:** the mandatory 30-pair minimum had no documented
  calibration. It is removed from development, regression, CI and release
  qualification, together with automatic quick-plus-full runs.
- **Repair:** a validated policy declares the decision owner, supported
  cells, baseline and candidate, estimands, inherited limits, family error,
  per-cell allocation, method, assumptions, looks, environment controls, cost
  caps and invalidation keys. Missing risk or resource choices are rejected,
  never filled silently. Evidence carries raw matched blocks, an alpha ledger,
  budget accounting and per-cell dependency identities. Reuse requires a
  prior PASS with every declared dependency unchanged.
- **CLI:** bare invocation and `--mode plan` start no benchmark subprocess;
  `--mode smoke --workload NAME` is one nonqualifying comparison with its true
  request count; `--mode qualify --policy FILE` is the only release path and
  stops on resolved cells, caps or the monotonic deadline. `--pairs N` is a
  positive-integer diagnostic override with no promotion authority; `--quick`
  is a deprecated smoke alias; conflicting arguments are rejected.
- **R1 outcome:** p95 needs about 4,761 blocks at the R1 allocation, above the
  120-block cap, so no campaign is started and C6 is UNPROVEN. This is a
  precise stop reason, not a refusal to implement the method.
- **Regression tests:** `tests/test_benchmark_policy.py` (37 tests), with the
  rebinding of `tests/test_benchmark_qualification.py` and
  `tests/test_r1_provenance.py` to the versioned evidence path. Historical
  replay of the archived 30-pair report is unchanged.
- **Residual risk:** the DKW design is conservative and may stay UNPROVEN
  often; a different validated method would require an explicit decision,
  documented coverage assumptions and independent tests before sampling.

## 4. Controls and mutations

| Control or mutation | Intended rejection | Observed reason | Final verdict |
|---|---|---|---|
| Structural positive control (four decisions, C1-C6 + C7) | none | accepted | PASS |
| Missing / extra / duplicate configuration | identity mismatch | `missing decision`, `unknown or malformed configuration`, `duplicate decision` | rejected |
| Missing / duplicate / unknown claim | identity mismatch | `claim_ids`, `unknown claim` | rejected |
| Missing blocker | incomplete blocker list | `blocking_claim_ids` | rejected |
| Promotion over UNPROVEN C7 | promotion gate | `promotion allowed over a non-PASS claim` | rejected |
| Null or non-list identities | type mismatch | `not a list of identities` | rejected |
| Relabelled decision id or verdict | identity / recomputation | `does not match`, `stored verdict` | rejected |
| Defaults changed | frozen field | `defaults changed` | rejected |
| Missing obligation mapping | coverage | `unmapped obligations` | rejected |
| Foreign case id in a mapping | referential integrity | `foreign case id` | rejected |
| Mapping over invalidated evidence | propagation | `is invalidated` | rejected |
| Fabricated PASS, removed case, duplicate/swapped evidence | evaluator weakness | checker reasons | rejected |
| Stale artifact hash, contradictory verdicts, dangling dependency | stale or inconsistent evidence | checker reasons | rejected |
| Transitive invalidation, missing supplemental | propagation / coverage | checker reasons | rejected |
| Fixed 30-pair report alone | no promotion authority | `no promotion authority` | rejected |
| Sequential summary falsified | recomputation from raw blocks | `does not match raw evidence` | rejected |
| Open p95 tail or zero denominator | no false precision | `open or invalid bound` | UNPROVEN, not PASS |
| Budget exceeded or not reconciled | bounded execution | `exceeds cap`, `do not match raw blocks` | rejected |

The full harness result is `r1/evidence/checker-mutations.json`; it exits
nonzero if any mutation is accepted.

## 5. Replay and evidence

Commands, artifacts and exit codes are recorded in `r1/evidence/commands.jsonl`
and reproduced by `docs/audit/m33-m40/replay.sh`: baseline mode runs only in a
pristine `8b984ba` worktree, prefix mode replays the pre-fix control at
`b96aa1a`, and candidate mode runs only in the repaired tree. Performance
replay is the plan (no benchmark subprocess) plus one explicit smoke
comparison; qualification is never automatic. The delivered R1 package
contains 105 obligations, 127 cases, 163 evidence records, 7 claims and 4
configuration decisions. The independent checker accepts it, and the mutation
harness rejects all 24 mutations for their intended reasons
(`r1/evidence/checker-mutations.json`, rerun on the final package with
identical results). All mandatory gates are listed in that script; no
aggregate test count discharges an individual obligation.

## 6. Independence and limitations

- The checker does not import the package builder, and the obligation map is
  validated against the checker's own evidence graph.
- This is same-author verification: self-review with an independent oracle and
  checker, not an independent human review.
- Live provider behaviour, task quality, provider cost and non-Linux platforms
  remain UNPROVEN. No live run is authorised, and C7 cannot be closed offline.
- Token figures are explicit `bytes/4` estimates; no tokenizer is bundled.

## 7. Per-claim verdicts

C1-C5: **qualified for the named offline scope only**, with the provenance
limits recorded above. C6: **UNPROVEN** under the sequential policy (no
performance PASS; p95 upper rank unreachable within the declared budget).
C7: **UNPROVEN**. Consequently all four configuration decisions are UNPROVEN
and none is promotable. Reopening triggers: any change to the measured code,
oracle, fixture, environment, policy or uncertainty bound, or any new
counterexample.
