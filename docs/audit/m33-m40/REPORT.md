# TERSE M33-M40 audit report

**Decision:** qualified only for the offline transport/renderer/recovery scope; release promotion is on hold. Live evaluation readiness and provider cost remain UNPROVEN.
**Owner:** Dzulkifli Anwar (`@dzul-x64`). **Mode:** repair + verification, self-review with independent oracles.
**Baseline and candidate:** `8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38` plus the local M33-M40 diff (`candidate_tree_digest` in `provenance.json`). `main` at `a678c02` is outside the assignment.
**Kit:** `/tmp/opencode/m33-m40` (LOCK.sha256 verified). **Oracle:** `m33-m40-oracle-v1`. **Environment:** Linux x86_64; Python 3.12.16, 3.13.16 and 3.14.10; Node v26.13.1; Bun 1.4.5; uv 0.13.9.
**Configurations:** V1/V2 hooks x oneshot/worker transport x legacy/adaptive renderer; defaults remain one-shot/legacy.
**Input manifest identity:** kit `LOCK.sha256`; the frozen inventory hash is `1553ffbdd447e1ac24a323b40ab59acc9330be7f238761713e062e36b4df140d`.
**Exclusions:** no live provider call (`TERSE_LIVE_EVAL` unset), no task-quality or provider-savings claim, no publication/default promotion, no independent human review.
**Assumptions:** the kit and baseline rows are trusted inputs; local git objects identify revisions; host runtimes are trusted tools whose absence is UNPROVEN, never a pass.
**Budget and acceptance:** one 30-pair benchmark after the last code change; M40 thresholds (warm p50 improvement, p95 <= 1.25x, fallback increase <= 0.05, 200 sustained requests, <= 2 starts, <= 30,000 KiB RSS growth). Any demonstrated mandatory violation is FAIL; missing evidence is UNPROVEN.

## 1. Claims and decisions

| Claim | Invariant and scope | Failure case | Method and independent oracle | Evidence | Status |
|---|---|---|---|---|---|
| C1 | A custom database owns only its own blob namespace and files | A clear/expiry on A removes B's bytes or an unrelated file | disposable A/B layouts, both orders; expected bytes and digests computed independently | STO-01..08 | PASS |
| C2 | One provider/request/attempt is counted once; provider total is authoritative | double count, silent unknown-as-zero, duplicate snapshot | frozen UsageEvent table checked against `summarize`/`paired_analysis` | ACC-01..11 | PASS |
| C3 | Visible source evidence binds content, order, symbol and body | swapped or reordered bodies accepted by membership | ordered verbatim matcher on independently built fixtures | SRC-01..10 | PASS |
| C4 | Qualification rejects malformed, missing or contradictory evidence | fractional/missing/partial counts still qualify | frozen one-field mutations through the real gate | QAL-01..20 | PASS |
| C5 | The audit trail preserves history and rejects fabricated evidence | dangling links, fabricated PASS, stale hashes | independent checker + mutation harness | AUD-01..12, SUP-D03-01/02 | PASS |
| C6 | Measured performance meets the M40 thresholds | a threshold is averaged away or promoted | 30 matched pairs, independent threshold arithmetic | AUD-D14-01..06 | PASS |
| C7 | Live evaluation readiness and provider cost are established | a soft limit is presented as a hard guarantee | guarded live route inspection; no model call | none | UNPROVEN |

## 2. Controls and mutations

| Control or mutation | Intended rejection | Observed reason | Final verdict |
|---|---|---|---|
| Original saved 30-pair report | none (positive control) | all four configurations qualified | accepted in historical scope |
| Historical replay against the current digest | stale provenance | `stale candidate digest` | rejected for current decisions |
| partial-recovery (1 of 32) | recovery cannot cover the batch | `recovery checked 1 of 32 expected transforms` | rejected |
| five-vs-one (1 of 5) | recovery cannot cover the batch | `recovery checked 1 of 5 expected transforms` | rejected; worker/legacy control still qualified |
| fractional-recovery (1.5) | counts are integers | `malformed recovery_checked` | rejected |
| no-successes (0/0 for 32) | outcomes reconcile with requests | `outcomes do not reconcile with requests` | rejected |
| missing-visibility (None) | explicit verdicts required | `malformed visible_meaning_failed` | rejected |
| missing-probe (0) | planned probe required | `planned probe missing` | rejected |
| missing-latency (p95 absent) | structured insufficiency, no crash | `p95_ms` | insufficient evidence |
| wrong-id (zero revision) | external revision identity | `does not resolve in this repository` | rejected |
| no-seed | frozen run-plan seed | `seed None is not the frozen run-plan seed` | rejected |
| swapped-source | ordered body ownership | `_source_evidence` returns false | rejected |
| provider-total 200 over 170 | authoritative provider total | 200 | accepted |
| snapshot-paired duplicate 100-token attempt | identity reconciliation | delta 0 | accepted |
| zero-snapshot both orders | measured zero beats unknown | 0 / 0 | accepted |
| stream-incomplete | terminal request decides | completed false | rejected as complete |

## 3. Findings and repairs

| Finding | Repair | Regression |
|---|---|---|
| Custom databases shared one `blobs/` directory, so `clear_all`/`purge_expired` deleted another database's bytes and unrelated files. | Each custom database now owns `blobs/db-<path identity>`; cleanup, orphan scan and pending deletions are confined to it. Legacy shared bytes remain readable by verified digest but are never deleted. | `tests/test_storage_ownership.py` |
| A provider total was replaced by a partial component sum (200 became 170). | The validated provider total is authoritative; components are used only when no total exists. | `tests/test_accounting_contract.py` |
| An unavailable snapshot could beat an explicit measured zero, and duplicate snapshots were summed twice in paired deltas. | Measured evidence wins over unknown; attempts reconcile by `(provider, request, attempt)` before aggregation. | `tests/test_accounting_contract.py` |
| Completion was `any(success)`, so a later incomplete request was hidden by an earlier success. | The terminal request decides completion. | `tests/test_accounting_contract.py` |
| Source evidence used unordered membership, accepting exchanged helper bodies. | Ordered, verbatim line binding; only explicit omission markers may skip lines. | `tests/test_source_evidence_contract.py` |
| The gate accepted one recovery for 32/5 transforms, fractional counts, non-reconciling outcomes, missing visibility/probes, a missing p95 (KeyError), a zero revision and a missing seed. | Counts are typed nonnegative integers; recovery must cover every expected transform; outcomes reconcile; visibility and one planned probe are explicit; latency omission is structured; revision resolves in the object store; seed equals the frozen plan. | `tests/test_benchmark_qualification.py`, `tests/test_qualification_contract.py` |

### Audit-trail repair (M38)

The historical manifest has 105 rows. `AUD-D01-06` pointed at `AUD-D03-06` and `AUD-D02-04` at `AUD-D03-05`, but neither `AUD-D03-06` nor `AUD-D03-05` has a historical definition. The M33-M40 copy keeps all 105 rows in their original order and changes only these two `dependants` arrays to `["AUD-D03-01"]` (exact original recovery). This is a **proposed repair**, not an invented historical observation. Two supplemental mandatory cases prove the paths directly: pass-through identity without a required blob, and recovery of every prior version after intervening edits (`tools/prove_supplemental.py` → `evidence/supplemental.json`). The independent checker rejects fabricated PASS, removed or duplicated identities, swapped evidence, stale hashes, contradictory outcomes and dangling or transitively invalidated dependencies.

## 4. Commands and observed results

All commands ran with `TERSE_LIVE_EVAL` and `PYTHONOPTIMIZE` unset. Each command's stdout/stderr and exit status are recorded separately in the replay evidence.

| Command | Result |
|---|---|
| `uv lock --check` | exit 0 |
| `uv run ruff check .` | exit 0, all checks passed |
| `uv run ruff format --check .` | exit 0, 125 files formatted |
| `uv run mypy --strict src/terse` | exit 0, 23 source files |
| `uv run pytest -q -ra` (3.12) | exit 0, 1018 collected |
| `uv run --python 3.13 pytest -q` | exit 0, 1018 collected |
| `uv run --python 3.14 pytest -q` | exit 0, 1018 collected |
| `uv run python benchmarks/adaptive_live_eval.py --dry-run --json` | exit 0 |
| `uv run python benchmarks/eval_paired.py --compiler-microbench` | exit 0 |
| `uv run python benchmarks/worker_paired.py --quick --json` | exit 0; correctly not qualifying (quick, 5 pairs) |
| `uv run python benchmarks/worker_paired.py --pairs 30 --json` | exit 0; 30 pairs; all four configurations `qualified` with no reasons |
| `uv build --wheel` + clean-venv smoke | exit 0; CLI, index, status, hooks install/uninstall and exact transform recovery verified outside the source tree |
| `git diff --exit-code 8b984ba… -- docs/audit/m25-m32/` | exit 0, historical package unchanged |
| `uv run --locked python "$KIT/verify.py" --baseline` | exit 0, 59 rows, 18 known failures reproduced |
| `uv run --locked python "$KIT/verify.py" --candidate` | exit 0, 51 Python + 8 Node passes |

## 4.1 Performance measurement (30 matched pairs, alternating arms)

Units are milliseconds; denominators are requests per arm. Sequential requests per arm are 570 for the ordinary workloads, 270 for `large_unicode` and 60 for `near_limit` (one warm-up excluded). Burst denominators are 32 requests (240 for `near_limit`). Percentiles p50/p95 are the uncertainty statement; no bootstrap CI is claimed for transport latency. Warm means after the single warm-up request; cold is the first request.

| Workload | Cold start one-shot/worker | Warm p50 one-shot → worker | Warm p95 one-shot → worker |
|---|---|---|---|
| `short_pass` | 287.88 / 312.61 | 266.86 → 0.79 | 440.08 → 2.35 |
| `verbose_test_failure` | 285.88 / 332.10 | 263.96 → 16.46 | 315.80 → 24.03 |
| `repetitive_rows` | 280.59 / 325.57 | 262.76 → 6.08 | 316.60 → 8.80 |
| `source_snippet` | 283.81 / 316.28 | 265.90 → 6.98 | 322.08 → 10.74 |
| `nested_data` | 272.93 / 320.74 | 268.66 → 13.23 | 316.58 → 20.14 |
| `precision_json` | 277.69 / 335.09 | 256.23 → 4.24 | 308.48 → 7.48 |
| `large_unicode` | 271.86 / 314.29 | 252.54 → 14.82 | 319.61 → 25.37 |
| `near_limit` (~3.5 MiB) | 1122.54 / 1455.27 | 1087.57 → 1012.75 | 1607.43 → 1613.74 |

- Warm p50 improves on all eight workloads. The worst p95 ratio is `near_limit` at `1.004x`, inside the `1.25x` bound. Fallback rates are equal between arms on every workload (increase `0`).
- Mixed orders (5 requests each, one 9 MiB payload): `oneshot:big-first` p50/p95 `1084.21/2945.38`, `oneshot:big-last` `852.34/2356.88`, `worker:big-first` `726.00/792.62`, `worker:big-last` `757.33/811.38`. Every scenario has probe `1/1`, leaves the oversized payload unchanged, and the worker restarts `0` times (the one-shot arm starts a process per request by design).
- Typed maps through the real bridge: `nested_data` `64,524 → 38,036` bytes and `precision_json` `33,552 → 17,652` bytes for the adaptive arm in both transports; per-request exact recovery and visible meaning are verified for each arm.
- Sustained run: 200 requests, 1 process start, p50 `25.43`, p95 `42.58`, peak RSS growth `1,804 KiB` (limit `30,000`).
- Byte counts are UTF-8 bytes. Token figures are explicit `bytes/4` estimates; no tokenizer is bundled, so exact tokenizer counts and provider usage remain unavailable and are never presented as measured tokens.

## 5. Decisions per configuration

| Configuration | Decision | Scope | Blocking conditions |
|---|---|---|---|
| `oneshot:legacy` | PASS / qualified | offline one-shot transport with the legacy renderer, 30 pairs | none in scope; live readiness UNPROVEN (C7) |
| `oneshot:adaptive` | PASS / qualified | offline one-shot transport with adaptive rendering | none in scope; live readiness UNPROVEN (C7) |
| `worker:legacy` | PASS / qualified | offline persistent worker with the legacy renderer | none in scope; live readiness UNPROVEN (C7) |
| `worker:adaptive` | PASS / qualified | offline persistent worker with adaptive rendering | none in scope; live readiness UNPROVEN (C7) |

All four decisions are within the measured offline scope only. Both FAIL and UNPROVEN block promotion: C7 (live readiness and provider cost) is UNPROVEN, so **release promotion remains on hold** and the defaults stay one-shot/legacy. `decisions.jsonl` records `defaults_changed: false` for every configuration.

## 6. Independence and limitations

- This is **self-review**: the author of the repair also wrote the regression tests. Oracles are independent of the production reducer (typed literal JSON decoder, ordered source matcher, frozen expected tables), but no distinct human reviewer was available.
- Absolute timings come from one 4-thread Linux host; they are comparative within this run only.
- Exact tokenizer counts and provider usage are unavailable offline. Byte counts are UTF-8 bytes and token figures are explicit `bytes/4` estimates, never measured tokens.
- Python 3.13/3.14 runs were executed locally; other platforms remain UNPROVEN.
- The SES standard was read from the bundled copy at the pinned revision.

## 7. Residual blockers, rollback and reopening

**Blockers:** strict live mode is refused because the OpenCode standalone command exposes no hard per-call token cap; task quality and provider cost stay UNPROVEN without an authorized live run.

**Rollback:** `terse uninstall`, or unset/`false` `transport` and `adaptiveRendering`. Defaults were not changed.

**Reopening triggers:** any change to the bridge, worker protocol, renderer, storage ownership, accounting semantics, qualification schema or audit oracles; an authorized live run; a provider command that gains a hard token cap; a new counterexample.
