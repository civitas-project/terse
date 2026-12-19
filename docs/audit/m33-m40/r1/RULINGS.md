# R1 rulings

Each ruling records what was decided, why, and what it costs if wrong.

1. **`expected_digest` kept as a redundant check.** The frozen baseline audit
   (`previous/baseline/audit_terse.py`) still calls
   `qualification(report, expected_digest='bad')` and expects
   `insufficient evidence`. Removing the keyword would break a frozen original
   check. It is now an additional caller check that can only add a reason; the
   trusted-context comparison runs regardless. Cost if wrong: a caller could
   believe the parameter still gates qualification, but the tests and the R1
   harness show a matching digest cannot rescue a relabelled report.

2. **Exact historical fixture registered by whole-report hash.** The original
   M25-M32 positive control must keep working. The immutable report is
   identified by the sha256 of its canonical serialization
   (`6c5c59bb…62cda`), never by fields it contains, so mutating any workload
   leaves the fixture identity and falls back to fresh-context validation.
   Cost if wrong: a report that exactly equals the historical fixture is
   qualified in historical scope; that is the intended replay, and its scope
   string says it is not a current qualification.

3. **Existing fixtures rebound.** `tests/test_qualification_contract.py` used a
   relabelled historical report as fresh evidence. It now uses an independently
   bound synthetic report from `tests/test_benchmark_qualification.py`; the
   original behavioural assertions (semantic mutations detected, legacy arm
   scoping) are preserved. Cost if wrong: the fresh fixture could hide a
   provenance interaction, which `tests/test_r1_provenance.py` covers directly.

4. **Two storage tests updated to the new contract.**
   `test_clear_all_refuses_symlinked_namespace_and_keeps_target` now expects the
   explicit refusal (the target stays untouched, and the database is no longer
   half-deleted). `test_b06_clear_all_never_descends_symlinked_subdir` keeps the
   security assertion (the target is never followed or deleted) and records
   that an unrelated planted link keeps the state directory. Cost if wrong: a
   tampered namespace blocks purge until repaired; that is the safe direction.

5. **Two-phase R1 package build.** The R1-MAP cases bind to the mutation
   harness output, which needs a built package. The bootstrap build excludes
   R1-MAP, the harness writes real results, and the final build includes them.
   Only the final inventory is frozen and delivered. Cost if wrong: the
   delivered package would reference a stale mutation artifact, which the
   checker's artifact hash would reject.

6. **Superseded by the benchmark addendum: no fixed count.** The 30-pair
   minimum had no documented calibration. Performance is now decided by a
   validated sequential policy, or stays UNPROVEN. The archived report stays an
   exact historical replay only. Cost if wrong: a conservative policy can leave
   a real improvement UNPROVEN; it can never promote a regression.

7. **R1-MAP evidence is the mutation harness exit.** The three mapping cases
   bind to `checker-mutations.json` selectors, which the harness writes only
   after every mutation is rejected for its intended reason. Cost if wrong: a
   mapping weakness not represented by these three mutations would be missed;
   the checker itself also validates every row on every run.

8. **Tree identity includes untracked content and bridge code.** The first R1
   measurement hashed `git diff` plus the status listing, which names an
   untracked file but not its content, and omitted `bridges/`. A later test
   edit therefore left the digest unchanged. The identity now hashes every
   untracked file's content (or symlink target) under the declared scope and
   includes `bridges`. The measurement was repeated after this change. Cost if
   wrong: nothing weaker than before; the digest is stricter, and a run is
   invalidated by any edit in scope.

9. **Equal alpha allocation across 24 cells.** The R1 policy splits a declared
   family-wise `0.05` equally. No cell is prioritized, so an equal split avoids
   inventing a ranking; it is an allocation, not a calibrated optimum. Cost if
   wrong: a cell that deserved more alpha stays UNPROVEN longer, never above
   the family budget.

10. **p95 declared unreachable before sampling.** A finite DKW upper p95 bound
    needs `epsilon < 0.05`, which is about 4,761 blocks at the R1 share, above
    the 120-block cap. No run is started for it and C6 is UNPROVEN. Cost if
    wrong: a feasible p95 would be missed; the feasibility calculation is a
    direct fixed point of the documented formula, and the cap is an explicit
    operator budget, not a statistical claim.

11. **Legacy fixed-count runs keep working but never promote.** `--pairs N`
    remains for diagnosis and `--quick` is a deprecated smoke alias. A report
    from that path carries `diagnostic_only` and is refused by qualification
    unless it is the exact registered historical fixture. Cost if wrong: a
    diagnostic report could look like a qualification to a reader who ignores
    its verdict; the CLI exit code and the claim status both say otherwise.

12. **Policy is an independent input, never a report field.** Qualification
    takes the policy from the caller; omitting it yields UNPROVEN performance,
    never a PASS. The report carries a copy only for identity checks. Cost if
    wrong: a caller could pass a weaker policy, which is visible in the policy
    digest and the alpha ledger rather than hidden in the report.
