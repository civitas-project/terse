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

**Setup:** `uv run python benchmarks/worker_paired.py --pairs 30` on Linux x86_64, Python `3.12.16`, Bun `1.4.5`, fixture seed `1234`, measured at commit `c48cca9` (a later bridge fix is lifecycle-only - stream error handling and pipe unref - and does not change the measured request path). The real TypeScript bridge runs under Bun against the real Python child with identical inputs and policy per arm; arm order alternates every pair. **No model request is made:** these are latency, byte and memory measurements, not task quality or provider savings.

### 3.1 Transport: one-shot vs persistent worker (warm sequential, 30 pairs)

| Workload | Warm p50 (ms) one-shot → worker | Warm p95 (ms) one-shot → worker | Process starts (30 x 20 requests) |
|---|---|---|---|
| `short_pass` | `432.57 -> 1.13` | `660.56 -> 3.57` | `600 -> 30` |
| `verbose_test_failure` | `328.32 -> 15.49` | `477.63 -> 27.98` | `600 -> 30` |
| `repetitive_rows` | `313.73 -> 7.19` | `504.88 -> 13.86` | `600 -> 30` |
| `source_snippet` | `359.89 -> 8.91` | `561.54 -> 22.72` | `600 -> 30` |
| `nested_data` | `308.56 -> 11.94` | `422.88 -> 21.10` | `600 -> 30` |
| `large_unicode` | `279.68 -> 15.09` | `343.63 -> 23.68` | `300 -> 30` |
| `near_limit` (~3.5 MiB) | `1,327.29 -> 1,048.79` | `1,432.87 -> 1,139.82` | `90 -> 30` |

- **Cold start** (first call, median): roughly equal, e.g. `verbose_test_failure` `351.4 -> 334.7 ms` and `near_limit` `1,348.6 -> 1,345.8 ms`. The worker pays interpreter startup once; the one-shot arm pays it on every request.
- **Bursts (8 concurrent):** warm p50 `verbose_test_failure` `957.04 -> 71.80 ms`, `repetitive_rows` `1,078.32 -> 44.10 ms`, `near_limit` `4,368.18 -> 1,144.88 ms`.
- **Sustained run:** `200` requests, `1` process start, p50 `12.82 ms`, p95 `19.77 ms`, RSS growth `1,512 KiB` over the run.
- **Fallback rate** (share of results left unchanged): equal between arms on every workload; the worker never introduced an unexpected fallback.
- **Exact wire bytes** (stdin + stdout, measured on the Python pipes): worker is smaller whenever a request reduces or carries a large payload (`near_limit` `7,175,248 -> 3,587,854 B`, `nested_data` `37,720 -> 19,090 B`), and slightly larger on tiny pass-throughs because of the ready/shutdown frames (`short_pass` `273 -> 364 B`, `verbose_test_failure` `1,873 -> 2,026 B`).

**Qualification:** the worker meets the promotion evidence (zero integrity failures in the protocol/process/acceptance suites, no unexpected fallback, one process per run, stable RSS, lower warm p50 and p95 on every workload) yet **remains opt-in** (`transport: "worker"`); defaults are unchanged.

### 3.2 Renderer: legacy vs adaptive (transport fixed to one-shot CLI)

| Workload | Model-visible bytes legacy → adaptive | Estimated tokens legacy → adaptive | Exact recovery |
|---|---|---|---|
| `nested_data` | `16,131 -> 9,509` (`-6,622`) | `4,033 -> 2,378` (`-1,655`) | `true` |
| all other workloads | unchanged | unchanged | `true` |

No workload regressed. Adaptive stays **opt-in** (`--adaptive-rendering`): a byte/token win on one workload is not evidence of task quality, so no default changes.

---

## 4. Scope & Limitations

- **Verified live workloads:** `opencode v2.5.1` + `9router` `/v1/chat/completions` (`24` pairs, `AC-14 PASS` scoped) and `agy 1.5.29` + `gemini-4-hydrogen-medium` (`3` pairs, pilot scale). *(Raw JSON outputs under `benchmarks/results/` are gitignored local logs; reproduce locally with `uv run python benchmarks/eval_paired.py`.)*
- **Fixture-verified only:** Native `/v1/messages`, `/v1/responses`, Claude Code, and Codex paths are verified against mock transports, official SDK suites, and loopback TCP tests rather than live paid API runs.
- **Offline microbenchmark:** Run `uv run python benchmarks/eval_paired.py --compiler-microbench` to check exact byte reduction ratios and recovery fidelity with no model API calls.
- **Offline IPC/renderer benchmark:** Run `uv run python benchmarks/worker_paired.py` (real TypeScript bridge + real Python child; `--pairs N`, `--quick`) to reproduce the transport and renderer numbers above. No model is called.
