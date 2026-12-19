# R1 benchmark policy

This document records the benchmark policy that supersedes fixed-count
sampling in R1. It is an audit input, not a product default: no transport or
renderer default is promoted by anything here.

## Decision

- There is no universal pair count. The historical 30-pair minimum had no
  documented calibration and is removed from development, regression, CI and
  release qualification.
- A performance claim is established only by a policy-valid sequential
  interval, or it stays UNPROVEN. A budget limits cost; it never establishes a
  claim.
- The inherited product limits are unchanged: warm p50 must strictly improve,
  the per-workload p95 ratio must be at most `1.25`, the fallback increase at
  most `0.05`, no unexpected fallback, and the sustained 200-request exposure
  must stay within two process starts and `30,000 KiB` RSS growth.

## Files

- `benchmark-policy.json`: the validated R1 policy used by the plan and by any
  explicit qualification request.
- `benchmark-policy.template.json`: the documented shape with every required
  choice unset. It is deliberately invalid until a decision owner fills it in.
- `BENCHMARK_POLICY.md`: this document (schema, method, constants, commands).

## Policy schema

The validator rejects missing, unknown or malformed fields and never fills a
risk or resource choice silently. `_`-prefixed keys are documentation only.

| Field | Meaning |
|---|---|
| `schema_version` | policy format, currently `1` |
| `policy_id`, `decision_owner` | who owns the decision and its name |
| `baseline`, `candidate` | the two arms; they must differ |
| `supported_cells` | `<workload>/<metric>` cells this policy can decide |
| `metrics` | per metric: `estimand`, inherited `limit`, `strict` |
| `family_alpha` | total acceptable family-wise error |
| `error_allocation` | explicit alpha share per supported cell; sum at most `family_alpha` |
| `method` | `dkw-cdf-sequential` |
| `assumptions` | declared coverage assumptions |
| `looks` | `every-block` looks and the `alpha/(k*(k+1))` spending |
| `environment_controls` | named environment values, `"unset"` or an exact value, enforced before sampling |
| `cost_caps` | `max_blocks_per_cell`, `max_requests`, `max_process_starts`, `max_wall_seconds` |
| `invalidation_keys` | dependency names whose change invalidates a cell |

## Sequential method

- **Looks.** Every matched block is one look. At look `k` a cell spends
  `share * 1/(k*(k+1))`. The sum over all looks is `share`, so optional
  stopping does not inflate error. Spending is recorded when a cell stops
  early, and a resumed decision continues the same ledger.
- **Independent unit.** One block is one independent unit. Calls inside a warm
  process are correlated and are never treated as replicates. A predeclared,
  block-id-seeded representative request preserves the request-level estimand.
- **Latency.** A DKW CDF band with `epsilon = sqrt(log(2/delta)/(2n))` is
  inverted at the required quantile. Latency has nonnegative support, so an
  unavailable lower rank is `0`. An unavailable upper rank is open, never the
  observed maximum.
- **Fallback.** One bounded difference in `[-1, 1]` per block with equal
  exposure; a two-sided Hoeffding radius `sqrt(2*log(2/delta)/n)`.
- **Verdicts.** PASS only when the whole interval satisfies the exact limit;
  FAIL only when the whole interval violates it; otherwise UNPROVEN. The p50
  claim keeps its strict inequality. A retained failed request fails the cell
  immediately.
- **Feasibility.** The p95 upper rank exists only while `epsilon < 0.05`. With
  the R1 allocation this needs about `4,761` blocks per cell, far above the
  `120` cap, so p95 is declared unreachable and no run is started for it.

## Invalidation and reuse

Every cell entry carries its dependency identity: source, tests, bridge,
fixtures, runtime, environment, workload, oracle, configuration and policy.
Evidence is reused only for a cell whose prior status is PASS and whose
declared invalidation keys are all unchanged; the original revision and a
source digest are kept. A change to a shared dependency invalidates every
dependent cell. Legacy fixed-count reports have no reusable identity.

## R1 policy values

- `family_alpha` is `0.05`: the decision owner's conventional two-sided
  family-wise risk, declared explicitly.
- The `0.05` is split equally across the 24 required cells
  (`0.002083333333333333` each). No cell is prioritized, so an equal split
  avoids inventing a ranking. This is an allocation, not a calibrated optimum.
- Cost caps are the operator's R1 budget for this workspace: `120` blocks per
  cell, `20,000` requests, `6,000` process starts and `900` seconds. They are
  resource limits, not statistical parameters.
- `TERSE_LIVE_EVAL` must be unset; it is enforced before any sampling.

## Commands

```sh
# Plan: starts no benchmark subprocess.
uv run --locked python benchmarks/worker_paired.py --mode plan \
  --policy docs/audit/m33-m40/r1/benchmark-policy.json --json

# One explicit wiring comparison; nonqualifying by construction.
uv run --locked python benchmarks/worker_paired.py --mode smoke \
  --workload short_pass --json

# Qualification only on explicit request, with a validated policy and budget.
uv run --locked python benchmarks/worker_paired.py --mode qualify \
  --policy docs/audit/m33-m40/r1/benchmark-policy.json --json
```

`--pairs N` remains only as an explicit diagnostic override with positive
integer validation and no promotion authority. `--quick` is a deprecated
bounded smoke alias. Conflicting arguments are rejected, and a bare invocation
only produces a plan.

## Fixed-count reference classification

The repository search
`git grep -nE 'MIN_PAIRS|--pairs|--quick|_expected_requests|worker_30|worker_quick|30[- ]pairs|30 matched|worker_paired.py'`
was classified as follows.

| Match | Class | Handling |
|---|---|---|
| `MIN_PAIRS` | active policy | removed |
| `--pairs` | diagnostic override | retained with positive-integer validation and no promotion authority |
| `--quick` | deprecated alias | bounded smoke comparison, warned on stderr |
| `_expected_requests` | legacy accounting | only for schema-2 replay/diagnosis; not a criterion |
| `worker_30`, `worker_quick` | active replay | replaced by `worker_plan` and `worker_smoke` |
| 30 pairs in `docs/audit/m25-m32/` | historical fixture | unchanged; exact replay only |
| 30 pairs in the pre-R1 `docs/audit/m33-m40/` package | signed-off historical data | unchanged |
| 30 pairs in `r1/obligations.jsonl` | frozen obligation identity | unchanged; the decision is now UNPROVEN |
| `pairs = 30` in qualification tests | descriptive fixture | not a criterion; the diagnostic refusal is tested separately |

No CI workflow calls the benchmark, so there is no hidden active schedule
outside these consumers.

## Scope limitations

- C7 (live readiness and provider cost) stays UNPROVEN: no live evaluation is
  authorized.
- Under the conservative DKW design, p95 (and in practice fallback) cannot be
  resolved inside the R1 budget, so C6 remains UNPROVEN rather than being
  claimed from a fixed-count run. This is a stated stop reason, not a refusal
  to implement the method.
- The archived 30-pair report stays a historical fixture with exact replay; it
  is never relabeled as current evidence.
- Only Linux x86_64, Python 3.12-3.14 and the pinned Bun/Node runtimes are
  exercised.

## Constant self-review

| Constant | Source | Units | Cost if wrong |
|---|---|---|---|
| `0.50`, `0.95` | estimand definitions (median, p95) | quantile | wrong claim, not a sample count |
| `1.25`, `0.05`, `0`, `200`, `2`, `30,000` | inherited product limits | ratio, rate, ms, requests, starts, KiB | product threshold changes without authorization |
| `1/(k*(k+1))` | predeclared spending; telescopes to 1 | fraction of a cell share | invalid optional-stopping guarantee |
| `2` in `log(2/delta)` and `2n` | two-sided DKW / Hoeffding | factor | wrong coverage |
| `0.002083333333333333` | equal split of `0.05` over 24 cells | alpha | weaker cells, but never above the family budget |
| `120`, `20,000`, `6,000`, `900` | operator R1 budget | blocks, requests, starts, seconds | cost only; the decision stays UNPROVEN |
| `20`, `3`, `10`, `1`, `8` | existing fixture sizes, warmup and burst concurrency | requests | different variance or cost, not a policy count |
