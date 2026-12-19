# R1 frozen decision context

Frozen before any R1 repair, from the R1 contract, the SES rules and the pre-fix
reproduction only. No candidate result was used to write this file.

## Identity

- Repository: `civitas-project/terse`, branch `m33-m40-audit`.
- R1 anchor: `b96aa1af1599d644257ac19230b795d19c6e3a65` (pre-fix control).
- Historical anchor: `8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38`.
- Pre-fix reproduction: `challenge.py` from the R1 kit produced 18 rows,
  12 failed assertions and six successful controls; the output is byte
  identical to the kit's `before.jsonl`
  (`sha256 9eaaa18f1203a692074c50e7675cb8652169e007310fbdb44f3c82563f047aa4`).
- Environment: Linux x86_64, Python 3.12.16 (also replayed on 3.13 and 3.14),
  Node and Bun from the pinned lockfile. Offline; `TERSE_LIVE_EVAL` unset.

## Intended decision

For each configuration `oneshot:legacy`, `oneshot:adaptive`, `worker:legacy`
and `worker:adaptive`: qualify only the offline transport, renderer, recovery,
qualification and performance behaviour that is demonstrated by verified
evidence. Never promote a default. C7 (live readiness and provider cost) stays
UNPROVEN because no live run is authorized or possible offline. A decision is
PASS only for its named offline scope; `promotion_allowed` and
`defaults_changed` stay false.

## Cost of a false acceptance

- F01: destructive loss of another workspace database or blob during a default
  purge. Irreversible; the highest cost in this assignment.
- F02: a forged or partial omission marker is accepted as preserved visible
  meaning, so a reduced result silently loses source evidence.
- F03: a relabeled or stale report is accepted as fresh provenance, so a
  qualification is attributed to the wrong revision, runtime or tree.
- F04: a decision is promoted while an obligation, blocker or evidence record
  is missing, duplicated, unknown or invalid.

## Risk profiles

| Finding | Profiles that apply | Obligations |
|---|---|---|
| F01 | baseline, stateful, critical | AUD-02, AUD-03, AUD-06, AUD-07, AUD-08 |
| F02 | baseline, decision, critical | AUD-01, AUD-03, AUD-04, AUD-05, AUD-07 |
| F03 | baseline, decision, critical | AUD-01, AUD-03, AUD-04, AUD-05, AUD-07 |
| F04 | baseline, decision, critical | AUD-04, AUD-05, AUD-07, AUD-08 |

## Supported inputs

- Offline POSIX filesystems with `dir_fd` and `O_NOFOLLOW` (Linux x86_64 is the
  only measured platform; other POSIX platforms remain UNPROVEN).
- Python 3.12, 3.13 and 3.14 for the pure core and the test suite.
- Synthetic workspaces, synthetic SQLite stores and disposable purge fixtures
  only. No personal data, no live provider, no paid call.
- Source-evidence inputs produced by the documented terse renderers (header,
  bounded `... [Lx-Ly: n ... omitted]` markers, recovery markers).

## Trust boundaries

- Trusted: the repository checkout, the R1 kit (verified by `LOCK.sha256`),
  the operator-supplied workspace root, and the frozen decision/claim
  identities.
- Untrusted: the workspace tree below the state anchor (symlinks, planted
  files, other databases), tool output, and every field of a submitted
  benchmark report.
- A parent directory never proves ownership: only a database's own
  association rows or an exclusive namespace do. Ambiguous legacy bytes are
  kept, never deleted.

## Expected case IDs per configuration

All four configurations share the claim set C1-C6 and the blocker C7; the R1
cases are separate from the original inventory and are listed per finding.

| Configuration | C1 storage | C2 accounting | C3 source | C4 qualification | C5 audit | C6 performance | C7 live |
|---|---|---|---|---|---|---|---|
| `oneshot:legacy` | R1-STO-* | ACC-* | R1-SRC-* | R1-QAL-* | R1-AUD-* | AUD-D14-* | blocker |
| `oneshot:adaptive` | R1-STO-* | ACC-* | R1-SRC-* | R1-QAL-* | R1-AUD-* | AUD-D14-* | blocker |
| `worker:legacy` | R1-STO-* | ACC-* | R1-SRC-* | R1-QAL-* | R1-AUD-* | AUD-D14-* | blocker |
| `worker:adaptive` | R1-STO-* | ACC-* | R1-SRC-* | R1-QAL-* | R1-AUD-* | AUD-D14-* | blocker |

R1 case families:

- `R1-STO-01..12`: default purge ownership, sibling survival, shared-byte
  ambiguity, expiry, interruption, concurrency and alias handling.
- `R1-SRC-01..10`: documented marker grammar and independent span binding.
- `R1-PRV-01..08`: trusted run context, one-field mutations and historical
  separation.
- `R1-DEC-01..12`: required configurations, claim identities, blocker,
  recomputed verdict, promotion refusal and full-checker mutations.
- `R1-MAP-01..03`: 105-obligation mapping completeness, foreign keys and
  invalidation propagation.
- `R1-BEN-01..13`: sequential policy, bounded plan/smoke, no fixed-count
  authority, raw-block integrity, alpha-ledger resume, open-tail handling,
  dependency invalidation, summary recomputation and historical replay.

## Addendum: benchmark sampling policy (supersedes the R1 section 6 sampling)

The benchmark addendum replaced the fixed-count instruction. The frozen
context above is unchanged; only the sampling path is superseded.

- There is no universal pair count. `--mode plan` starts nothing, `--mode
  smoke` is one explicit nonqualifying comparison, and `--mode qualify
  --policy FILE` is the only release path, bounded by requests, process starts
  and a monotonic deadline.
- The policy is an independent input with explicit risks, allocation, looks,
  environment controls and cost caps. Missing choices are rejected.
- Evidence is reused only for unchanged declared dependencies; a stale cell is
  invalidated with its dependency trace.
- The R1 allocation cannot resolve p95 (about 4,761 blocks needed, 120
  allowed), so C6 stays UNPROVEN and no default is promoted.
