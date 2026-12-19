# Benchmarks & Empirical Evidence

## Summary: What We Measured

Terse evaluates token efficiency with matched, apples-to-apples paired runs comparing **Baseline (Native / Observe-only)** vs **Terse** on identical workspaces, prompts, and models. Task correctness is judged afterward by an independent test suite (never self-graded by the model), and token savings come strictly from provider-reported usage rather than byte estimates.

- **OpenCode + `terse intercept` (24 matched pairs / 48 runs):** **`+51.91%`** token savings on `balanced` and **`+53.37%`** on `max`, with identical pass rates (`21/24` vs `21/24`, `0` regressions).
- **Antigravity (`agy 1.5.29` Plugin, 3 matched pairs / 6 runs):** **`+8.60%`** uncached savings and **`+11.88%`** total context savings (`-22.7%` tool calls), with `3/3` vs `3/3` tasks passing.

### Reading the Tables

- **`Accepted Tasks`:** Number of tasks passing the independent post-run test suite in Baseline vs Terse.
- **`in/req`:** Average input tokens billed per model API call.
- **`cache_hit_ratio`:** Share of input tokens served from the provider's prompt/KV cache.
- **`Paired CI95`:** 95% confidence interval across matched task pairs.
- **`uncached total_tokens` vs `all_context_tokens`:** Uncached `input + output` tokens vs total context processed (`input + cache_read + output`).

---

## 1. OpenCode HTTP Interceptor (`terse intercept`) - Full 24-Pair Suite

**Setup:** `opencode v2.5.1` + local `9router` (`nvidia/nvidia/nemotron-3.5-super-vl-120b-a12b`, `temperature=0.0`), `24` matched pairs (`48` runs) across `8` coding workloads (`3` trials each), run inside validated `bubblewrap` sandboxes with out-of-sandbox pytest oracles.

| Profile | Accepted Tasks | Total Tokens (Base -> Terse) | Primary Saving (`tokens / accepted`) | Mean Per-Pair Saving | Paired CI95 | `in/req` | `cache_hit_ratio` | Artifact |
|---|---|---|---|---|---|---|---|---|
| **`balanced`** (default `--optimize`) | `21/24` vs `21/24` (`0` regressions) | `1,373,681 -> 660,536` (`-713,145`) | **`+51.91%`** (`65,413.38 -> 31,454.10`) | **`+51.24%`** | **`[+50.58%, +53.24%]`** | `10,047.6 -> 5,676.5` (`-43.5%`) | `52.11% -> 59.63%` | `benchmarks/results/interceptor-qualify-v6-9router.json` |
| **`max`** (opt-in `--trim-system-prompt`) | `21/24` vs `21/24` (`0` regressions) | `1,295,863 -> 604,244` (`-691,619`) | **`+53.37%`** (`61,707.76 -> 28,773.52`) | **`+56.41%`** | **`[+44.60%, +59.37%]`** | `9,991.5 -> 4,790.0` (`-52.1%`) | `47.47% -> 43.42%` | `benchmarks/results/interceptor-qualify-v7-9router.json` |

### Per-Workload Breakdown (Primary Savings)

| Workload | `balanced` Profile | `max` Profile | Why It Saves |
|---|---|---|---|
| `explore-components` | `+74.64%` | `+82.68%` | Turn-0 repo map eliminates blind directory scanning |
| `compile-context` | `+74.90%` | `+82.43%` | Tool-schema pruning + compact file lists |
| `verbose-test-fix` | `+63.20%` | `+52.19%` | Pytest output filtering + exact recovery handle |
| `multi-file-refactor` | `+57.58%` | `+61.67%` | Cross-file AST grounding + folded file reads |
| `investigate-failure` | `+47.20%` | `+51.34%` | Keeps errors/tracebacks while cutting noise |
| `recover-evidence` | `+47.18%` | `+49.44%` | Keeps lines matching the query |
| `repair-bug` | `+27.55%` | `+31.11%` | Keeps preconditions while pruning unused tool schemas |
| `implement-multi` | `0/3` accepted (`-22.0%` raw) | `0/3` accepted (`-41.5%` raw) | Multi-step task timed out/incomplete in both baseline and treatment |

**Takeaway:** `balanced` is the recommended default because it leaves the system prompt untouched, keeps KV-cache hits higher (`59.63%`), and delivers tighter variance (`[+50.58%, +53.24%]`). Use `max` on short sessions where shrinking the initial system prompt saves more than cache warm-up.

---

## 2. Antigravity (`agy 1.5.29` Plugin) - 3-Task Paired Live Evaluation

**Setup:** `agy 1.5.29` (`gemini-4-hydrogen-medium`), `3` paired coding tasks (`6` runs, alternating arm order), independent `pytest -q tests/` + `git diff tests/` oracle. Runs through the native `.agents/plugins/terse/` bundle (`PreInvocation`, `PostToolUse`, MCP `context`/`recover`) without an HTTP proxy.

| Task | Oracle Pass (Nat / Terse) | Uncached `total_tokens` (`input + output`) | `all_context_tokens` (`input + cache_read + output`) | Tool Calls (Nat / Terse) | Wall Time (Nat / Terse) |
|---|---|---|---|---|---|
| `verbose-test-fix` | `1/1` vs `1/1` | `29,514 -> 28,435` (**`+3.66%`**) | `87,780 -> 90,394` (`-2.98%`) | `5 -> 7` | `22.43s -> 31.16s` |
| `multi-file-bugfix` | `1/1` vs `1/1` | `31,944 -> 29,247` (**`+8.44%`**) | `120,988 -> 111,630` (**`+7.73%`**) | `9 -> 6` | `29.70s -> 31.35s` |
| `scheduler-backoff-fix` | `1/1` vs `1/1` | `31,507 -> 27,286` (**`+13.40%`**) | `121,651 -> 89,146` (**`+26.72%`**) | `8 -> 4` | `27.86s -> 25.41s` |
| **Aggregate (`3` tasks)** | **`3/3` vs `3/3`** | **`92,965 -> 84,968` (`+8.60%`)** | **`330,419 -> 291,170` (`+11.88%`)** | **`22 -> 17`** | **`79.99s -> 87.92s`** |

- **Token breakdown:** `input_tokens` `89,084 -> 81,655` (**`+8.34%`**); `cache_read_tokens` `237,454 -> 206,202` (**`+13.16%`**); `output_tokens` `3,881 -> 3,313` (**`-14.64%`**).
- **Plugin telemetry:** Turn-0 repo map injected on all 3 Terse runs (`0` on native); `7` tool outputs retained (`67,767 B` original bytes stored in `.terse/blobs/`); observed command outputs sent to the model dropped `63,865 B -> 8,857 B` (`-86.1%`).

### Why `agy` Plugin Savings (~9-12%) Differ from OpenCode Proxy Savings (~52-53%)

1. **Unpruned native prefix (~15.8k tokens per call):** Antigravity talks straight to its managed backend without a custom model `baseURL`, so Terse cannot prune its built-in system prompt or 60+ tool schemas on the wire.
2. **Short sessions (`n=3`, 4-6 calls per task):** On short bug fixes, savings come from Turn-0 repo mapping avoiding exploratory calls (for example, `scheduler-backoff-fix` dropped from `8` to `4` tool calls, saving `+26.72%` total context) and `PostToolUse` shrinking large tool outputs (`-82%` to `-92%` bytes per call). Longer sessions with more test/file noise gain more as savings compound across turns.

---

## 3. Offline IPC & Renderer Microbenchmark

**Historical setup (archived fixed-count run):** the figures below come from `docs/audit/m25-m32/results/worker_paired-30pairs.json`, measured at candidate HEAD `a678c02` plus the M25-M32 working diff (`diff_digest 1efc5bd0…`) on Linux x86_64 (Intel i5-3320M, 4 threads, 11 GiB RAM), Python `3.12.16`, uv `0.13.9`, Bun `1.4.5`, Node `v26.13.1`, fixture seed `1234`. The real TypeScript bridge ran under Bun against the real Python child with identical inputs and policy per arm; arm order alternated every pair. **No model request was made.** The current CLI is sequential and evidence-driven (`--mode plan|smoke|qualify`); this archived report is replayed only as a historical fixture and cannot authorize a current claim. Historical figures from earlier revisions are intentionally not mixed into this table.

### 3.1 Transport: one-shot vs persistent worker (warm sequential, 30 pairs, 8 workloads)

| Workload | Warm p50 (ms) one-shot → worker | Warm p95 (ms) one-shot → worker | Process starts |
|---|---|---|---|
| `short_pass` | `285.71 -> 0.89` | `544.58 -> 3.07` | `600 -> 30` |
| `verbose_test_failure` | `279.18 -> 16.97` | `492.55 -> 28.77` | `600 -> 30` |
| `repetitive_rows` | `277.72 -> 6.73` | `488.16 -> 16.39` | `600 -> 30` |
| `source_snippet` | `283.61 -> 6.95` | `369.48 -> 11.33` | `600 -> 30` |
| `nested_data` | `278.25 -> 15.41` | `499.72 -> 27.05` | `600 -> 30` |
| `precision_json` | `291.35 -> 4.88` | `469.29 -> 10.75` | `600 -> 30` |
| `large_unicode` | `302.47 -> 20.70` | `557.00 -> 49.74` | `300 -> 30` |
| `near_limit` (~3.5 MiB) | `1,092.14 -> 944.61` | `1,300.66 -> 1,257.30` | `90 -> 30` |

- **near_limit:** the worker is faster than one-shot on both percentiles (`-13.5%` p50, `-3.3%` p95). Burst p50: `4,567.83 -> 1,593.39 ms`.
- **Profiling (kept separate from the final numbers):** feeding a 3.5 MiB frame in 4 KiB chunks took `160.66 ms` before and `20.20 ms` after resuming `FrameSplitter` scans; `filter_tool_output` on the same payload took `503 ms` before and `102 ms` after prefilters that preserve every `looks_sensitive` verdict.
- **Sustained run:** `200` requests, `1` process start, p50 `14.46 ms`, p95 `30.03 ms`, peak RSS `68,060 KiB`, RSS growth `2,864 KiB`.
- **Per-request attribution:** every request carries a pre-dispatch key; counts reconcile (`570/570`, `270/270`, `60/60` unique keys per arm) and each changed result's marker was recovered and compared to **that request's** original bytes. Zero recovery mismatches; pass-through results were compared against the parent's own digest of the input. Visible-meaning verdicts are now required: missing text is UNPROVEN, and typed literal tokens reject `-0`/`0`, `1`/`true`, `1.20E+003`/`1200`, `"float:1e-400"`/a number, and swapped owners.
- **Exact wire bytes** (stdin + stdout): `near_limit` `7,175,248 -> 3,587,854 B`, `nested_data` `37,720 -> 19,090 B`, `precision_json` `18,626 -> 9,543 B`; tiny pass-throughs grow slightly from the ready/shutdown frames (`short_pass` `273 -> 364 B`).

**Qualification (historical schema v2):** all four configurations were `qualified` with no reasons on that archived run: worker with legacy, adaptive on one-shot, adaptive on worker and combined. The v2 gate required real V1 `tool.execute.after` and V2 `execute.after` runs (both `2/2` transforms verified there), exact request counts, unique IDs, finite and non-negative metrics, consistent percentiles, no unexpected transform, and matching context-table body association. That report is now historical replay only: under the sequential policy it carries no current promotion authority. Defaults are unchanged: worker and adaptive remain **opt-in**.

### 3.2 Renderer: legacy vs adaptive

| Workload | Model-visible bytes legacy → adaptive | Estimated tokens legacy → adaptive | Exact recovery | Visible meaning |
|---|---|---|---|---|
| `nested_data` | `16,131 -> 9,509` (`-6,622`) | `4,033 -> 2,378` (`-1,655`) | `true` | `true` |
| `precision_json` | `8,388 -> 4,413` (`-3,975`) | `2,097 -> 1,104` (`-993`) | `true` | `true` |
| all other workloads | unchanged | unchanged | `true` | `true` |

Through the real bridge the four transport/renderer combinations agree: `nested_data` `64,524 -> 38,036 B` and `precision_json` `33,552 -> 17,652 B` for the adaptive arm, with `4/4` per-request recoveries verified. A real context producer (40 indexed files, 16 omitted) renders `12,238 -> 10,505 B` (`3,060 -> 2,627` estimated tokens) with every ref and body visible and each body associated with its own row. Byte figures are UTF-8 bytes; token figures are explicitly `bytes/4` estimates - no approved tokenizer is bundled, so exact tokenizer counts and provider usage remain unavailable offline.

A mixed oversized/normal burst (one 9 MiB request beside three normal ones, both orders) transforms every normal result, leaves the oversized result unchanged, verifies each recovery, and lets a follow-up probe succeed on both transports with no worker restart.

---

## 4. Scope & Limitations

- **Verified live workloads:** `opencode v2.5.1` + `9router` `/v1/chat/completions` (`24` pairs, `AC-14 PASS` scoped) and `agy 1.5.29` + `gemini-4-hydrogen-medium` (`3` pairs, pilot scale). *(Raw JSON outputs under `benchmarks/results/` are gitignored local logs; reproduce locally with `uv run python benchmarks/eval_paired.py`.)*
- **Fixture-verified only:** Native `/v1/messages`, `/v1/responses`, Claude Code, and Codex paths are verified against mock transports, official SDK suites, and loopback TCP tests rather than live paid API runs.
- **Offline microbenchmark:** Run `uv run python benchmarks/eval_paired.py --compiler-microbench` to check exact byte reduction ratios and recovery fidelity with no model API calls.
- **Offline IPC/renderer benchmark:** Run `uv run python benchmarks/worker_paired.py --mode plan --json` (starts no benchmark subprocess), `--mode smoke --workload short_pass --json` (one explicit wiring comparison, nonqualifying), and only with an explicit validated policy and budget `--mode qualify --policy <policy.json> --json`. The legacy `--pairs N` is a diagnostic override with no promotion authority; `--quick` is a deprecated smoke alias. No model is called.
- **Prepared live evaluation (never run automatically):** `uv run python benchmarks/adaptive_live_eval.py --dry-run --json` validates the legacy-vs-adaptive paired configuration and accounting offline. A real run additionally needs `--tasks <manifest.json>`, `TERSE_LIVE_EVAL=1`, `TERSE_EVAL_MODEL` and positive `TERSE_EVAL_MAX_TOKENS` / `TERSE_EVAL_MAX_WALL_SECONDS`; without all of them it refuses before any subprocess or network call. This run was offline: no model was called, and provider savings and task quality remain **unverified** until such an authorized run exists.
