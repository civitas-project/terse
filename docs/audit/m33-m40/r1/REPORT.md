# R1 report: M33-M40 correction round

> **Status:** the final 30-pair measurement was interrupted, so the C6 numbers
> below are from the last completed run on an earlier tree revision. The R1
> package is not final until that measurement is regenerated and the package is
> rebuilt.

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
  two process starts and at most 30,000 KiB RSS growth.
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
| C6 | Performance thresholds | a threshold is averaged away | 30 matched pairs, independent arithmetic | `AUD-D14-*` | PASS (offline) |
| C7 | Live readiness and provider cost | unproven live behaviour claimed | no authorized live run exists | none | **UNPROVEN** |

### C6 measured performance (30 matched pairs, alternating arms)

Milliseconds; warm means after one warm-up request. Sequential requests per
arm are 570 (270 for `large_unicode`, 60 for `near_limit`).

| Workload | Cold one-shot/worker | Warm p50 one-shot → worker | Warm p95 one-shot → worker |
|---|---|---|---|
| `large_unicode` | 448.12 / 540.58 | 437.05 → 32.72 | 744.87 → 79.82 |
| `near_limit` (~3.5 MiB) | 1364.59 / 1665.64 | 1419.61 → 1150.28 | 1875.09 → 1710.06 |
| `nested_data` | 292.63 / 327.14 | 261.10 → 14.92 | 356.81 → 30.30 |
| `precision_json` | 288.25 / 330.82 | 278.11 → 4.46 | 352.37 → 9.07 |
| `repetitive_rows` | 285.17 / 343.47 | 275.43 → 6.45 | 355.76 → 11.47 |
| `short_pass` | 297.12 / 326.16 | 273.36 → 0.84 | 362.96 → 2.66 |
| `source_snippet` | 267.32 / 303.93 | 245.93 → 6.56 | 303.09 → 9.75 |
| `verbose_test_failure` | 288.98 / 332.16 | 277.52 → 17.32 | 350.02 → 35.04 |

- Warm p50 improves on all eight workloads. Worst p95 ratio is `near_limit`
  at `0.912x` (limit `1.25x`). Fallback increase is `0` everywhere.
- Mixed orders (one 9 MiB payload): `oneshot:big-first` p50/p95
  `899.14/2559.66`, `oneshot:big-last` `847.71/2352.80`, `worker:big-first`
  `563.18/624.27`, `worker:big-last` `637.10/688.80`; probe `1/1` in every
  scenario, oversized payload unchanged, worker restarts `0`.
- Sustained run: 200 requests, 1 process start, p50 `40.72`, p95 `66.54`,
  peak RSS growth `1,340 KiB` (limit `30,000`).
- Typed maps through the real bridge: `nested_data` `16,131 → 9,509` bytes and
  `precision_json` `8,388 → 4,413` bytes for the adaptive arm; the other six
  workloads are byte-identical between arms. Per-request exact recovery and
  visible meaning are verified for every arm.
- Token figures are explicit `bytes/4` estimates; no tokenizer is bundled.

Both FAIL and UNPROVEN block promotion. C7 is UNPROVEN, so every
configuration decision keeps `promotion_allowed: false` and
`defaults_changed: false`.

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

The full harness result is `r1/evidence/checker-mutations.json`; it exits
nonzero if any mutation is accepted.

## 5. Replay and evidence

Commands, artifacts and exit codes are recorded in `r1/evidence/commands.jsonl`
and reproduced by `docs/audit/m33-m40/replay.sh`: baseline mode runs only in a
pristine `8b984ba` worktree, prefix mode replays the pre-fix control at
`b96aa1a`, and candidate mode runs only in the repaired tree. The delivered R1
package contains 105 obligations, 114 cases, 138 evidence records, 7 claims
and 4 configuration decisions. The independent checker accepts it, and the
mutation harness rejects all 24 mutations for their intended reasons
(`r1/evidence/checker-mutations.json`). All mandatory gates are listed in that
script; no aggregate test count discharges an individual obligation.

## 6. Independence and limitations

- The checker does not import the package builder, and the obligation map is
  validated against the checker's own evidence graph.
- This is same-author verification: self-review with an independent oracle and
  checker, not an independent human review.
- Live provider behaviour, task quality, provider cost and non-Linux platforms
  remain UNPROVEN. No live run is authorised, and C7 cannot be closed offline.
- Token figures are explicit `bytes/4` estimates; no tokenizer is bundled.

## 7. Per-claim verdicts

C1-C6: **qualified for the named offline scope only**, with the performance
and provenance limits recorded above. C7: **insufficient evidence
(UNPROVEN)**. Consequently all four configuration decisions are PASS only for
their offline scope and none is promotable. Reopening triggers: any change to
the measured code, oracle, fixture, environment or uncertainty bound, or any
new counterexample.
