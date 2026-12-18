# Audit plan and claims register (M25)

- **Audit ID:** TERSE-M25-M32
- **Baseline:** `a678c02ffe135444a964a43bdba95ab93ed3d39e` (tree `27358a1c…`), branch `m25-m32-audit`.
- **Brief:** `TERSE_M25-M32_Audit_SubQ_Savant_1.4.md` (untracked source, sha256 `c6db1fc1…`).
- **Standard:** SES Audit Standard v0.1.0, pinned `de4bcf4…`. The pinned `rules.yaml`, `specification/AUD.md` and `evidence/REPORT-TEMPLATE.md` **could not be read**: this environment has no network access. The operational rules reproduced in the brief were applied, and this gap is disclosed rather than hidden.
- **Package:** `docs/audit/m25-m32/` (`manifest.json`, `obligations.jsonl`, `results/`, `replay.sh`, this plan and `REPORT.md`).

## Decision and scope

Audit the whole TERSE checkout for the claims it makes about exact recovery, model-visible meaning, per-request evidence, accounting, qualification and delivery, then repair locally and requalify. Production defaults are **not** changed: one-shot transport and legacy rendering remain the defaults. No paid or live provider call, credential, global configuration change, push, release or merge is part of this audit.

Out of scope, with reasons:

- **Live model quality and provider cost.** No paid call is authorised; task quality and provider savings stay UNPROVEN. The live route is audited offline for guards, deadlines and accounting only.
- **Real OpenCode/Antigravity harness processes.** Not installed as live runtimes here; hooks and generators are exercised through the repository's mocked surfaces, which are labelled as mocked. The real TypeScript bridge *is* exercised under Bun.
- **Formal proof.** No claim reaches the "proven" level: all qualified claims are empirical, over the named workloads and host.

## Trusted input manifest

Trusted: tracked sources at the baseline, the brief, `uv.lock` versions, deterministic synthetic fixtures (seed 1234), and the previously reported findings ledger as *starting controls only*.

Untrusted: tool output, model-visible text, provider usage events, stream snapshots, stored blobs and recovery refs, any benchmark report (including earlier ones), and installed harness configuration outside the repository.

## Risk, configurations, acceptance

Risk is high because a false pass in this evidence chain would promote unverified behaviour into a default. Configurations judged separately: `worker_legacy`, `adaptive_oneshot`, `adaptive_worker`, `combined`, and `live_evaluation_readiness`. Acceptance limits are frozen in `manifest.json` (30 pairs, 1.25x p95, +0.05 fallback, 2 starts, 30,000 KiB RSS growth). No tolerance overrides an integrity failure or a lost eligible result.

Assumptions: the brief is the binding spec because the SES files were unreadable; Bun 1.4.5 is available; no provider call is needed; latency is host-specific on this 4-thread machine.

## Claims register

Each row is a claim, not a result. Obligation IDs are stable and their expected outcomes were frozen in `obligations.jsonl` **before** any check ran; the judged report never defines its own expectations. Status starts at UNPROVEN and is filled in by `tools/record.py` from observed evidence only.

| Domain | Claim | Obligations | Planned independent check |
|---|---|---|---|
| D01 Information integrity | The text delivered to the model still means the original after reduction. | AUD-D01-01…06 | Per-request visible text compared by an independent typed oracle; fake-marker control. |
| D02 Identity | Path, root, tool, range, selectors, history and session identify content. | AUD-D02-01…05 | Swapped owners, cross-workspace refs, dotfiles, intervening edits, incomplete metadata. |
| D03 Recovery | Each request restores its exact original. | AUD-D03-01…04 | Shared blobs, swapped handles, absent/ambiguous markers, corrupt storage. |
| D04 Serialisation | Spelling, type, Unicode, whitespace, order and multiplicity survive. | AUD-D04-01…06 | Typed literal tokens; split UTF-8; depth; exact frame cap. |
| D05 Context optimisation | Decisive evidence, references, ownership, spans and failures are retained. | AUD-D05-01…05 | 40-file context; verbose failure; duplicate short names; exact spans; no byte regression. |
| D06 IPC | Deadlines, partial writes, backpressure, saturation, crash, restart and teardown behave. | AUD-D06-01…06 | Oversized isolation; saturation fallback; kill/restart; deadline; teardown. |
| D07 Storage | Atomic visibility, concurrency, interruption, staleness, relocation and cleanup. | AUD-D07-01…05 | Disposable stores; purge/reindex; relocation; outside-workspace cleanup. |
| D08 Accounting | Every billed operation is counted exactly once; subsets, disjoint and unknown differ. | AUD-D08-01…12 | 170/120 cases, total-only, measured zero, conflicts, duplicates, retries, coverage. |
| D09 Evaluation | Independent typed oracles reject false matches and grade correctness without usage. | AUD-D09-01…09 | The M28 negative-control table plus a positive control. |
| D10 Qualification | Missing, stale, non-finite, contradictory or incomplete evidence cannot qualify. | AUD-D10-01…16 | One-field mutations of a complete valid report through the real gate. |
| D11 Resources | Spend, time, memory, processes and retries are bounded before and during dispatch. | AUD-D11-01…10 | Fake clock, executor spy, one-token cap with a 100-token mock, shared ledger. |
| D12 Security and privacy | Isolation, redaction and non-system authority hold with inert fixtures. | AUD-D12-01…05 | Containment, authority-isolation tests, artifact secret scan, no persisted payload. |
| D13 Compatibility | V1/V2 OpenCode, proxy JSON/SSE, hooks, CLI and MCP recovery work. | AUD-D13-01…05 | Real Bun bridge for both hook generations; proxy and CLI/MCP suites; mocked surfaces labelled. |
| D14 Performance | Cold, warm, burst, sustained and near-limit results are separate and bounded. | AUD-D14-01…06 | 30 matched pairs, alternating arms, p50/p95, failures counted. |
| D15 Delivery | The built wheel installs, configures, upgrades, uninstalls and rolls back. | AUD-D15-01…05 | Clean temporary environment; packaged bridge; manual options preserved. |

Every domain has an in-scope row; no domain is excluded. The matrix expands when tracing reveals another path (for example a hook generation the runner never registered).

## Method

1. Reproduce each starting control and each new counterexample with a test that fails for the intended reason.
2. Fix the owner, then search sibling callers for the same assumption.
3. Mark dependent evidence stale and replay it with the corrected evaluator.
4. Keep negative controls after every fix.
5. Never rewrite historical results; label them superseded or unverified instead.

## Ledger

Progress is recorded in `.superpowers/sdd/TERSE_M25-M32_Audit_SubQ_Savant_1.4/progress.md` (git-ignored scratch) so execution can resume after a context reset. The obligations file is the durable record.
