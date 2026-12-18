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

**Setup:** `uv run python benchmarks/worker_paired.py --pairs 30` on Linux x86_64, Python `3.12.16`, uv `0.13.9`, Bun `1.4.5`, Node `v26.13.1`, fixture seed `1234`, measured at reviewed HEAD `a4c88ae` plus the M09-M16 working diff (`diff_digest a56a1d8de473`). The real TypeScript bridge runs under Bun against the real Python child with identical inputs and policy per arm; arm order alternates every pair. **No model request is made:** these are latency, byte and memory measurements, not task quality or provider savings. Historical figures measured at `c48cca9` are intentionally not mixed into this table; they remain in the repository history.

### 3.1 Transport: one-shot vs persistent worker (warm sequential, 30 pairs, 8 workloads)

| Workload | Warm p50 (ms) one-shot → worker | Warm p95 (ms) one-shot → worker | Process starts |
|---|---|---|---|
| `short_pass` | `381.86 -> 1.21` | `535.56 -> 4.19` | `600 -> 30` |
| `verbose_test_failure` | `373.62 -> 20.94` | `496.21 -> 46.49` | `600 -> 30` |
| `repetitive_rows` | `381.97 -> 11.42` | `513.30 -> 22.95` | `600 -> 30` |
| `source_snippet` | `293.44 -> 9.52` | `389.04 -> 14.90` | `600 -> 30` |
| `nested_data` | `252.77 -> 17.79` | `323.68 -> 25.21` | `600 -> 30` |
| `precision_json` | `248.73 -> 6.75` | `321.68 -> 10.83` | `600 -> 30` |
| `large_unicode` | `251.49 -> 18.34` | `308.81 -> 28.50` | `300 -> 30` |
| `near_limit` (~3.5 MiB) | `1,198.54 -> 1,344.97` | `1,624.56 -> 1,747.53` | `90 -> 30` |

- **Regression reported:** `near_limit` is the one workload where the worker is slower in warm sequential p50/p95 (`+12.2%` / `+7.6%`, inside the `1.25x` gate). The aggregate still improves, and the gate reports this rather than hiding it.
- **Bursts (8 concurrent):** warm p50 `verbose_test_failure` `1,588.06 -> 125.24 ms`, `nested_data` `923.19 -> 75.66 ms`, `precision_json` `878.57 -> 22.28 ms`, `near_limit` `4,053.82 -> 1,155.71 ms`.
- **Sustained run:** `200` requests, `1` process start, p50 `16.44 ms`, p95 `25.77 ms`, peak RSS `68,684 KiB`, RSS growth `1,956 KiB`.
- **Recovery:** every changed result's unique `blob:` reference recovered to its exact original input in both arms; zero recovery mismatches.
- **Exact wire bytes** (stdin + stdout, measured on the Python pipes): worker is smaller whenever a request reduces or carries a large payload (`near_limit` `7,175,248 -> 3,587,854 B`, `nested_data` `37,720 -> 19,090 B`, `precision_json` `18,626 -> 9,543 B`), and slightly larger on tiny pass-throughs because of the ready/shutdown frames (`short_pass` `273 -> 364 B`, `verbose_test_failure` `1,873 -> 2,026 B`).

**Qualification thresholds (unchanged, documented):** a candidate stays unqualified when there is no warm p50 latency improvement, when any workload's worker p95 exceeds one-shot by more than `1.25x`, when the worker fallback rate exceeds one-shot by more than `0.05`, when a sustained run shows more than `2` worker process starts or more than `30,000 KiB` RSS growth. A `--quick` run can never qualify a default. The gate additionally rejects any recovery mismatch, any missing verified recovery where a result changed, any unexpected fallback on an eligible workload, any adaptive arm that loses every eligible result, and any mixed oversized/normal burst that loses a normal result. The gate is itself tested with injected bad results in `tests/test_benchmark_qualification.py`.

**Result:** the worker passes the gate (`qualified`, no reasons) yet remains **opt-in** (`transport: "worker"`); defaults are unchanged.

### 3.2 Renderer: legacy vs adaptive (transport fixed to one-shot CLI)

| Workload | Model-visible bytes legacy → adaptive | Estimated tokens legacy → adaptive | Exact recovery |
|---|---|---|---|
| `nested_data` | `16,131 -> 9,509` (`-6,622`) | `4,033 -> 2,378` (`-1,655`) | `true` |
| `precision_json` | `8,388 -> 4,413` (`-3,975`) | `2,097 -> 1,104` (`-993`) | `true` |
| all other workloads | unchanged | unchanged | `true` |

No workload regressed. Through the real bridge (V1/V2 hook, both transports) the four transport/renderer combinations agree: `nested_data` `64,524 -> 38,036 B` and `precision_json` `33,552 -> 17,652 B` for the adaptive arm, with verified recovery and no recovery failures. A real context producer (40 indexed files) renders `12,238 -> 10,505 B` (`3,060 -> 2,627` estimated tokens) with every ref and body still visible. Adaptive stays **opt-in** (`adaptiveRendering: true` / `--adaptive-rendering`): a byte/token win is not evidence of task quality, so no default changes.

A mixed oversized/normal burst (one 9 MiB request beside three normal ones) transforms exactly the three normal results, leaves the oversized result unchanged, and recovers exactly - on both transports.

---

## 4. Scope & Limitations

- **Verified live workloads:** `opencode v2.5.1` + `9router` `/v1/chat/completions` (`24` pairs, `AC-14 PASS` scoped) and `agy 1.5.29` + `gemini-4-hydrogen-medium` (`3` pairs, pilot scale). *(Raw JSON outputs under `benchmarks/results/` are gitignored local logs; reproduce locally with `uv run python benchmarks/eval_paired.py`.)*
- **Fixture-verified only:** Native `/v1/messages`, `/v1/responses`, Claude Code, and Codex paths are verified against mock transports, official SDK suites, and loopback TCP tests rather than live paid API runs.
- **Offline microbenchmark:** Run `uv run python benchmarks/eval_paired.py --compiler-microbench` to check exact byte reduction ratios and recovery fidelity with no model API calls.
- **Offline IPC/renderer benchmark:** Run `uv run python benchmarks/worker_paired.py` (real TypeScript bridge + real Python child; `--pairs N`, `--quick`) to reproduce the transport and renderer numbers above. No model is called.
- **Prepared live evaluation (never run automatically):** `uv run python benchmarks/adaptive_live_eval.py --dry-run --json` validates the legacy-vs-adaptive paired configuration and accounting offline; a real run needs `TERSE_LIVE_EVAL=1` plus `TERSE_EVAL_MODEL` and is not executed by this harness. Provider savings and task quality stay **unverified** until such an authorized run exists.
