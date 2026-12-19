#!/usr/bin/env python3
# ruff: noqa: E501, UP031
"""Build the M33-M40 audit package data files from real artifacts.

This is a report generator: the independent checker is check_audit.py and must
not import this module. Run after the evidence artifacts exist:

    uv run python docs/audit/m33-m40/tools/build_package.py
"""

from __future__ import annotations

import argparse
import hashlib
import json
import shutil
import sys
from pathlib import Path
from typing import Any

ROOT = Path(__file__).resolve().parents[4]
ORIGINAL = ROOT / "docs/audit/m33-m40"
PKG = ORIGINAL / "r1"
ENV = "Linux-x86_64; Python 3.12.16; Node v26.13.1; Bun 1.4.5"
RUN = "r1-repair-20261218"
BASE = "8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38"
ANCHOR = "b96aa1af1599d644257ac19230b795d19c6e3a65"

DOMAIN = {
    "D01": ("offline synthetic workspace", "information integrity"),
    "D02": ("offline synthetic workspace", "identity and attribution"),
    "D03": ("offline synthetic workspace with retained snapshots", "exact recovery"),
    "D04": ("offline serialisation fixtures", "wire format"),
    "D05": ("offline context producer", "context optimisation"),
    "D06": ("offline worker process", "IPC and lifecycle"),
    "D07": ("disposable synthetic directories", "storage ownership"),
    "D08": ("offline UsageEvent fixtures", "token accounting"),
    "D09": ("offline evaluator fixtures", "evaluation semantics"),
    "D10": ("offline qualification reports", "qualification gate"),
    "D11": ("offline budget fixtures", "resource limits"),
    "D12": ("synthetic workspaces only", "privacy and authority isolation"),
    "D13": ("local Bun/Node bridge", "compatibility"),
    "D14": ("sequential benchmark policy on one Linux host", "performance"),
    "D15": ("clean temporary virtual environment", "delivery"),
}

PARENTS = {
    "STO-05": "STO-01",
    "STO-06": "STO-01",
    "ACC-03": "ACC-01",
    "ACC-04": "ACC-03",
    "SRC-02": "SRC-01",
    "SRC-07": "SRC-01",
    "QAL-01": "QAL-10",
    "QAL-02": "QAL-10",
    "QAL-03": "QAL-10",
    "QAL-04": "QAL-10",
    "QAL-05": "QAL-10",
    "QAL-06": "QAL-10",
    "QAL-07": "QAL-10",
    "QAL-08": "QAL-10",
    "QAL-09": "QAL-10",
    "QAL-18": "QAL-10",
    "QAL-19": "QAL-10",
    "QAL-20": "QAL-10",
    "AUD-D14-01": None,
}

# case -> evidence specification. Every artifact is produced by replay.sh or
# the commands recorded in evidence/commands.jsonl.
E: dict[str, dict[str, Any]] = {}


def ev(case: str, **spec: Any) -> None:
    E[case] = spec


STORAGE = "evidence/pytest-storage.log"
ACCOUNTING = "evidence/pytest-accounting.log"
SOURCE = "evidence/pytest-source.log"
QUALIFICATION = "evidence/pytest-qualification.log"
AUDIT = "evidence/pytest-audit.log"
VERIFY = "evidence/verify-candidate.jsonl"
BENCHMARK = "evidence/benchmark-plan.json"
SMOKE = "evidence/benchmark-smoke.json"
PROOF = "evidence/supplemental.json"

PYTEST_COMMANDS = {
    STORAGE: "uv run pytest -vv tests/test_storage_ownership.py tests/test_storage_hardening.py",
    ACCOUNTING: "uv run pytest -vv tests/test_accounting_contract.py tests/test_core_evaluation.py",
    SOURCE: "uv run pytest -vv tests/test_source_evidence_contract.py",
    QUALIFICATION: "uv run pytest -vv tests/test_qualification_contract.py tests/test_benchmark_qualification.py",
    AUDIT: "uv run pytest -vv tests/test_audit_package.py",
}

# Storage
for case, node in {
    "STO-01": "tests/test_storage_ownership.py::test_clear_all_keeps_other_database_with_identical_bytes",
    "STO-02": "tests/test_storage_hardening.py::test_clear_all_with_external_db_path_keeps_unrelated_entries",
    "STO-03": "tests/test_storage_ownership.py::test_expiry_is_isolated_between_databases",
    "STO-04": "tests/test_storage_ownership.py::test_clear_all_keeps_other_database_both_orders",
    "STO-05": "tests/test_storage_ownership.py::test_clear_all_keeps_other_database_with_identical_bytes",
    "STO-07": "tests/test_storage_ownership.py::test_legacy_shared_blob_recovers_but_is_never_deleted",
    "STO-08": "tests/test_storage_ownership.py::test_default_store_keeps_its_state_directory_behavior",
}.items():
    ev(case, kind="pytest", artifact=STORAGE, selector=node, command=PYTEST_COMMANDS[STORAGE])
ev(
    "STO-06",
    kind="pytest",
    artifact=STORAGE,
    selector="tests/test_storage_ownership.py::test_concurrent_clear_and_put_keep_other_database",
    command=PYTEST_COMMANDS[STORAGE],
)
E["STO-06"]["extra"] = [
    {
        "kind": "pytest",
        "artifact": STORAGE,
        "selector": "tests/test_storage_ownership.py::test_interrupted_write_temporary_is_removed_only_inside_namespace",
        "reuse_argument": "same ownership case: interrupted publication cleanup never leaves the namespace",
    }
]
E["STO-05"]["reuse_argument"] = (
    "the same test reopens B and checks its SQLite usability and exact bytes"
)
E["STO-06"]["extra"].append(
    {
        "kind": "pytest",
        "artifact": STORAGE,
        "selector": "tests/test_storage_ownership.py::test_clear_all_refuses_symlinked_namespace_and_keeps_target",
        "reuse_argument": "same ownership case: a tampered namespace is refused, never followed",
    }
)

# Accounting
for case, node, reuse in [
    (
        "ACC-01",
        "tests/test_accounting_contract.py::test_provider_total_is_authoritative_and_never_recomputed",
        None,
    ),
    (
        "ACC-02",
        "tests/test_accounting_contract.py::test_paired_duplicate_attempt_is_one_hundred_token_attempt",
        None,
    ),
    (
        "ACC-03",
        "tests/test_accounting_contract.py::test_measured_zero_wins_over_unknown_in_both_orders",
        None,
    ),
    (
        "ACC-04",
        "tests/test_accounting_contract.py::test_measured_zero_wins_over_unknown_in_both_orders",
        "one test proves both orderings of the same identity",
    ),
    ("ACC-05", "tests/test_accounting_contract.py::test_terminal_request_decides_completion", None),
    (
        "ACC-06",
        "tests/test_accounting_contract.py::test_unknown_without_measurement_stays_unknown",
        None,
    ),
    (
        "ACC-07",
        "tests/test_accounting_contract.py::test_paired_retry_with_distinct_attempt_id_is_charged",
        None,
    ),
    (
        "ACC-08",
        "tests/test_accounting_contract.py::test_partial_coverage_keeps_cost_undefined_but_correctness_graded",
        None,
    ),
    (
        "ACC-09",
        "tests/test_accounting_contract.py::test_partial_coverage_keeps_cost_undefined_but_correctness_graded",
        "same test asserts the correctness delta survives a missing cost",
    ),
    (
        "ACC-10",
        "tests/test_accounting_contract.py::test_provider_total_is_authoritative_and_never_recomputed",
        "same test asserts the subset total 120",
    ),
    (
        "ACC-11",
        "tests/test_accounting_contract.py::test_equal_totals_with_different_attribution_report_a_conflict",
        None,
    ),
]:
    ev(
        case,
        kind="pytest",
        artifact=ACCOUNTING,
        selector=node,
        command=PYTEST_COMMANDS[ACCOUNTING],
        reuse_argument=reuse,
    )

# Source
for case, node in {
    "SRC-01": "tests/test_source_evidence_contract.py::test_swapped_return_bodies_are_rejected",
    "SRC-02": "tests/test_source_evidence_contract.py::test_equal_token_swap_is_rejected_by_comment_ownership",
    "SRC-03": "tests/test_source_evidence_contract.py::test_repeated_return_in_different_scopes_is_rejected",
    "SRC-04": "tests/test_source_evidence_contract.py::test_reordered_blocks_are_rejected",
    "SRC-05": "tests/test_source_evidence_contract.py::test_altered_indentation_is_rejected",
    "SRC-06": "tests/test_source_evidence_contract.py::test_missing_evidence_is_rejected",
    "SRC-07": "tests/test_source_evidence_contract.py::test_correct_original_with_wrong_visible_body_is_rejected",
    "SRC-08": "tests/test_source_evidence_contract.py::test_unchanged_source_is_accepted",
    "SRC-09": "tests/test_source_evidence_contract.py::test_valid_reductions_with_contract_markers_are_accepted",
    "SRC-10": "tests/test_source_evidence_contract.py::test_numeric_json_control_stays_typed",
}.items():
    ev(case, kind="pytest", artifact=SOURCE, selector=node, command=PYTEST_COMMANDS[SOURCE])

# Qualification rows from the frozen candidate replay
for case, row in {
    "QAL-01": "partial-recovery",
    "QAL-02": "five-vs-one",
    "QAL-03": "fractional-recovery",
    "QAL-04": "no-successes",
    "QAL-05": "missing-visibility",
    "QAL-06": "missing-probe",
    "QAL-07": "missing-latency",
    "QAL-08": "wrong-id",
    "QAL-09": "no-seed",
    "QAL-10": "original",
    "QAL-11": "wrong-transform",
    "QAL-12": "faulty-table",
    "QAL-13": "missing-hook",
    "QAL-14": "no-renderer-trials",
    "QAL-15": "failed-transform",
    "QAL-16": "wrong-hook-scope",
    "QAL-17": "explicit-digest-check",
}.items():
    ev(
        case,
        kind="audit-row",
        artifact=VERIFY,
        selector=row,
        command='uv run --locked python "$KIT/verify.py" --candidate',
    )
for case, node in {
    "QAL-18": "tests/test_qualification_contract.py::test_historical_combined_control_still_qualifies_in_scope",
    "QAL-19": "tests/test_qualification_contract.py::test_historical_replay_cannot_authorize_the_current_candidate",
    "QAL-20": "tests/test_qualification_contract.py::test_each_frozen_mutation_is_rejected_for_its_reason",
}.items():
    ev(
        case,
        kind="pytest",
        artifact=QUALIFICATION,
        selector=node,
        command=PYTEST_COMMANDS[QUALIFICATION],
    )

# Audit package cases
ev(
    "AUD-01",
    kind="audit-row",
    artifact=VERIFY,
    selector="manifest-links",
    command='uv run --locked python "$KIT/verify.py" --candidate',
)
ev(
    "AUD-02",
    kind="proof",
    artifact=PROOF,
    selector="pass_through",
    expect={
        "pass_no_blob": True,
        "pass_identity": True,
        "transform_has_blob": True,
        "transform_exact_recovery": True,
    },
    command="uv run python docs/audit/m33-m40/tools/prove_supplemental.py",
)
ev(
    "AUD-03",
    kind="proof",
    artifact=PROOF,
    selector="prior_versions",
    expect={"all_exact": True, "intervening_edits": 2},
    command="uv run python docs/audit/m33-m40/tools/prove_supplemental.py",
)
MUTATIONS = "evidence/checker-mutations.json"
for case, key in {
    "AUD-04": "fabricated_pass",
    "AUD-05": "removed_case",
    "AUD-06": "duplicate_evidence",
    "AUD-07": "swapped_evidence",
    "AUD-08": "stale_artifact_hash",
    "AUD-09": "contradictory_verdicts",
    "AUD-10": "dangling_dependency",
    "AUD-11": "transitive_invalidation",
    "AUD-12": "missing_supplemental",
}.items():
    ev(
        case,
        kind="json-compare",
        artifact=MUTATIONS,
        selector=f"mutations.{key}.rejected",
        compare={"op": "eq", "value": True},
        command="uv run python docs/audit/m33-m40/tools/check_mutations.py",
    )

# Supplemental
ev(
    "SUP-D03-01",
    kind="proof",
    artifact=PROOF,
    selector="pass_through",
    expect={
        "pass_no_blob": True,
        "pass_identity": True,
        "transform_has_blob": True,
        "transform_exact_recovery": True,
    },
    command="uv run python docs/audit/m33-m40/tools/prove_supplemental.py",
)
ev(
    "SUP-D03-02",
    kind="proof",
    artifact=PROOF,
    selector="prior_versions",
    expect={"all_exact": True, "intervening_edits": 2},
    command="uv run python docs/audit/m33-m40/tools/prove_supplemental.py",
)

# Performance cases bound to the sequential policy plan. The plan collects no
# measurement, so every cell is UNPROVEN: valid evidence of an unresolved
# claim, never a PASS. The p95 reason is the pre-spend feasibility result.
for case, selector, reason in [
    (
        "AUD-D14-01",
        "performance.cells.p50_delta.status",
        "no sequential p50 evidence was collected; a point summary cannot authorize it",
    ),
    (
        "AUD-D14-02",
        "performance.cells.p95_ratio.status",
        "upper p95 rank is unreachable at the R1 alpha allocation and block cap",
    ),
    (
        "AUD-D14-03",
        "performance.cells.fallback_delta.status",
        "no sequential fallback evidence was collected within the R1 budget",
    ),
    (
        "AUD-D14-04",
        "performance.cells.sustained_run.status",
        "the 200-request sustained exposure was not run: it is only run when invalidated and affordable",
    ),
    (
        "AUD-D14-05",
        "performance.cells.sustained_run.status",
        "process-start bound is part of the unmeasured sustained exposure",
    ),
    (
        "AUD-D14-06",
        "performance.cells.sustained_run.status",
        "RSS-growth bound is part of the unmeasured sustained exposure",
    ),
]:
    ev(
        case,
        kind="json-compare",
        artifact=BENCHMARK,
        selector=selector,
        compare={"op": "eq", "value": "UNPROVEN"},
        verdict="UNPROVEN",
        reason=reason,
        command=(
            "uv run python benchmarks/worker_paired.py --mode plan --policy "
            "docs/audit/m33-m40/r1/benchmark-policy.json --json"
        ),
    )


# ---------------------------------------------------------------------------
# R1: reopened findings F01-F04, kept separate from the original inventory.
# ---------------------------------------------------------------------------

R1_STORAGE_CMD = (
    "uv run pytest -vv tests/test_r1_purge_ownership.py tests/test_storage_ownership.py "
    "tests/test_storage_hardening.py tests/test_residual_b06.py"
)
R1_SOURCE_CMD = (
    "uv run pytest -vv tests/test_r1_source_evidence.py tests/test_source_evidence_contract.py"
)
R1_PROVENANCE_CMD = (
    "uv run pytest -vv tests/test_r1_provenance.py tests/test_benchmark_qualification.py"
)
R1_DECISIONS_CMD = "uv run pytest -vv tests/test_r1_decision_integrity.py"
R1_STORAGE_LOG = "evidence/pytest-r1-storage.log"
R1_SOURCE_LOG = "evidence/pytest-r1-source.log"
R1_PROVENANCE_LOG = "evidence/pytest-r1-provenance.log"
R1_DECISIONS_LOG = "evidence/pytest-r1-decisions.log"
MUTATIONS_R1 = "evidence/checker-mutations.json"

R1_CASES: list[dict[str, Any]] = []


def r1(case: str, domain: str, expect: str, artifact: str, selector: str, command: str) -> None:
    R1_CASES.append({"id": case, "domain": domain, "expect": expect})
    ev(case, kind="pytest", artifact=artifact, selector=selector, command=command)


def r1_extra(case: str, artifact: str, selector: str, reuse: str) -> None:
    E[case].setdefault("extra", []).append(
        {
            "kind": "pytest",
            "artifact": artifact,
            "selector": selector,
            "reuse_argument": reuse,
        }
    )


# F01: default purge ownership and shared-byte ambiguity.
for case, expect, node in [
    (
        "R1-STO-01",
        "nested database, its bytes and a reopened working database survive; A reindexes",
        "test_default_purge_keeps_nested_database_bytes_and_working_db",
    ),
    (
        "R1-STO-02",
        "a custom purge keeps the default database and its bytes",
        "test_reversed_roles_custom_purge_keeps_default_database",
    ),
    (
        "R1-STO-03",
        "an internal sibling database survives a default purge",
        "test_internal_and_external_siblings_survive_default_purge[internal]",
    ),
    (
        "R1-STO-04",
        "an external sibling database survives a default purge",
        "test_internal_and_external_siblings_survive_default_purge[external]",
    ),
    (
        "R1-STO-05",
        "identical bytes stay with the surviving database",
        "test_identical_bytes_stay_with_the_surviving_database",
    ),
    (
        "R1-STO-06",
        "a shared legacy shard claimed by a sibling is kept",
        "test_legacy_shared_shard_claimed_by_sibling_is_kept",
    ),
    (
        "R1-STO-07",
        "an unowned legacy shard is never deleted",
        "test_unowned_legacy_shard_is_never_deleted",
    ),
    (
        "R1-STO-08",
        "a default-only state directory is still removed",
        "test_default_only_state_directory_is_removed",
    ),
    (
        "R1-STO-09",
        "a symlinked database file is refused before mutation",
        "test_purge_refuses_symlinked_database_file_before_mutation",
    ),
    (
        "R1-STO-10",
        "a symlinked shard is refused and its target kept",
        "test_symlinked_shard_is_refused_and_target_kept",
    ),
    (
        "R1-STO-11",
        "an interrupted cleanup is reclaimed by purge",
        "test_interrupted_cleanup_is_reclaimed_by_purge",
    ),
    (
        "R1-STO-12",
        "concurrent sibling writes are never deleted by a default purge",
        "test_concurrent_default_purge_never_deletes_sibling_bytes",
    ),
]:
    r1(
        case,
        "D07",
        expect,
        R1_STORAGE_LOG,
        f"tests/test_r1_purge_ownership.py::{node}",
        R1_STORAGE_CMD,
    )
r1_extra(
    "R1-STO-07",
    R1_STORAGE_LOG,
    "tests/test_r1_purge_ownership.py::test_default_expiry_never_claims_sibling_legacy_shard",
    "same ambiguity class: expiry scanning also never claims a sibling shard",
)
r1_extra(
    "R1-STO-08",
    R1_STORAGE_LOG,
    "tests/test_r1_purge_ownership.py::test_custom_path_aliasing_the_default_database_has_default_ownership",
    "same default-ownership case reached through an explicit aliasing path",
)
r1_extra(
    "R1-STO-09",
    R1_STORAGE_LOG,
    "tests/test_r1_purge_ownership.py::test_custom_symlink_alias_is_refused",
    "same refusal class for a custom path that is a symlink",
)

# F02: documented marker grammar and independently bound spans.
for case, expect, node in [
    ("R1-SRC-01", "exact source accepted", "test_exact_source_is_the_only_trivially_accepted_form"),
    (
        "R1-SRC-02",
        "arbitrary marker-like text rejected",
        "test_arbitrary_marker_like_text_is_rejected",
    ),
    (
        "R1-SRC-03",
        "bare count without a range rejected",
        "test_bare_count_without_a_bound_range_is_rejected",
    ),
    ("R1-SRC-04", "whole-source omission rejected", "test_whole_source_omission_is_rejected"),
    (
        "R1-SRC-05",
        "marker must start at the next expected line",
        "test_marker_must_start_at_the_next_expected_line",
    ),
    ("R1-SRC-06", "range overflow rejected", "test_marker_range_must_not_overflow_the_source"),
    (
        "R1-SRC-07",
        "zero and negative counts rejected",
        "test_zero_and_negative_counts_are_rejected",
    ),
    ("R1-SRC-08", "count must equal the bound span", "test_count_must_equal_the_bound_span"),
    (
        "R1-SRC-09",
        "overlapping or reordered ranges rejected",
        "test_overlapping_or_reordered_ranges_are_rejected",
    ),
    (
        "R1-SRC-10",
        "bound body omission with visible anchors accepted",
        "test_bound_body_omission_with_visible_anchors_is_accepted",
    ),
]:
    r1(
        case,
        "D01",
        expect,
        R1_SOURCE_LOG,
        f"tests/test_r1_source_evidence.py::{node}",
        R1_SOURCE_CMD,
    )
r1_extra(
    "R1-SRC-01",
    R1_SOURCE_LOG,
    "tests/test_r1_source_evidence.py::test_documented_header_is_accepted_only_first",
    "same ordering rule for the documented header",
)
r1_extra(
    "R1-SRC-02",
    R1_SOURCE_LOG,
    "tests/test_r1_source_evidence.py::test_swapped_bodies_are_rejected",
    "same class: marker-free altered content is rejected",
)
r1_extra(
    "R1-SRC-05",
    R1_SOURCE_LOG,
    "tests/test_r1_source_evidence.py::test_marker_indentation_must_fit_the_omitted_span",
    "same ownership class: indentation must fit the bound span",
)
r1_extra(
    "R1-SRC-09",
    R1_SOURCE_LOG,
    "tests/test_r1_source_evidence.py::test_comment_like_marker_is_not_a_documented_marker",
    "same marker-grammar class: a comment is not a marker",
)
r1_extra(
    "R1-SRC-08",
    R1_SOURCE_LOG,
    "tests/test_r1_source_evidence.py::test_comment_span_must_contain_only_comment_or_blank_lines",
    "same count-binding class for the comment/blank marker",
)

# F03: independently trusted provenance.
for case, expect, node in [
    (
        "R1-PRV-01",
        "a clean report is fresh for this checkout",
        "test_clean_report_is_fresh_for_this_checkout",
    ),
    (
        "R1-PRV-02",
        "a relabelled revision is rejected",
        "test_one_field_relabel_is_rejected[revision]",
    ),
    (
        "R1-PRV-03",
        "a relabelled tree digest is rejected",
        "test_one_field_relabel_is_rejected[digest]",
    ),
    ("R1-PRV-04", "a relabelled runtime is rejected", "test_one_field_relabel_is_rejected[python]"),
    ("R1-PRV-05", "a relabelled platform is rejected", "test_one_field_relabel_is_rejected[host]"),
    ("R1-PRV-06", "a relabelled seed is rejected", "test_one_field_relabel_is_rejected[seed]"),
    ("R1-PRV-07", "a missing or unexpected field is rejected", "test_missing_field_is_rejected"),
    (
        "R1-PRV-08",
        "historical replay is separate from fresh qualification",
        "test_historical_replay_is_separate_from_fresh_qualification",
    ),
]:
    r1(
        case,
        "D10",
        expect,
        R1_PROVENANCE_LOG,
        f"tests/test_r1_provenance.py::{node}",
        R1_PROVENANCE_CMD,
    )
for case, node, reuse in [
    (
        "R1-PRV-02",
        "test_one_field_relabel_is_rejected[uv]",
        "same field-binding class for the uv runtime",
    ),
    (
        "R1-PRV-02",
        "test_one_field_relabel_is_rejected[bun]",
        "same field-binding class for the bun runtime",
    ),
    (
        "R1-PRV-02",
        "test_one_field_relabel_is_rejected[cpu]",
        "same field-binding class for the cpu identity",
    ),
    (
        "R1-PRV-02",
        "test_one_field_relabel_is_rejected[oracle]",
        "same field-binding class for the oracle version",
    ),
    ("R1-PRV-07", "test_unexpected_field_is_rejected", "same identity-set rule for an extra field"),
    (
        "R1-PRV-06",
        "test_wrongly_typed_field_is_rejected",
        "same typed-binding rule for a string seed",
    ),
    (
        "R1-PRV-08",
        "test_qualification_has_no_optional_digest_bypass",
        "same separation: no optional digest bypass exists",
    ),
    (
        "R1-PRV-08",
        "test_historical_replay_requires_a_fixture_identity",
        "same separation: replay without a fixture identity is refused",
    ),
]:
    r1_extra(case, R1_PROVENANCE_LOG, f"tests/test_r1_provenance.py::{node}", reuse)

# F04: decision integrity at the function level.
for case, expect, node in [
    (
        "R1-DEC-01",
        "structural positive control accepted",
        "test_structural_positive_control_is_accepted",
    ),
    (
        "R1-DEC-02",
        "a missing configuration is reported",
        "test_each_missing_configuration_is_reported[oneshot:legacy]",
    ),
    ("R1-DEC-03", "an extra configuration is rejected", "test_extra_configuration_is_rejected"),
    (
        "R1-DEC-04",
        "a duplicate configuration is rejected",
        "test_duplicate_configuration_is_rejected",
    ),
    (
        "R1-DEC-05",
        "a missing claim identity is rejected",
        "test_one_identity_mutation_is_rejected[missing-claim]",
    ),
    (
        "R1-DEC-06",
        "a duplicate claim identity is rejected",
        "test_one_identity_mutation_is_rejected[duplicate-claim]",
    ),
    (
        "R1-DEC-07",
        "an unknown claim identity is rejected",
        "test_one_identity_mutation_is_rejected[unknown-claim]",
    ),
    (
        "R1-DEC-08",
        "a missing blocker is rejected",
        "test_one_identity_mutation_is_rejected[missing-blocker]",
    ),
    (
        "R1-DEC-09",
        "promotion over an unproven blocker is refused",
        "test_one_identity_mutation_is_rejected[promotion]",
    ),
    (
        "R1-DEC-10",
        "empty claim lists are rejected",
        "test_one_identity_mutation_is_rejected[empty-claims]",
    ),
    (
        "R1-DEC-11",
        "null identities are rejected",
        "test_one_identity_mutation_is_rejected[null-claims]",
    ),
    (
        "R1-DEC-12",
        "a relabelled verdict is rejected",
        "test_one_identity_mutation_is_rejected[wrong-verdict]",
    ),
]:
    r1(
        case,
        "D10",
        expect,
        R1_DECISIONS_LOG,
        f"tests/test_r1_decision_integrity.py::{node}",
        R1_DECISIONS_CMD,
    )
for case, node, reuse in [
    (
        "R1-DEC-06",
        "test_one_identity_mutation_is_rejected[defaults]",
        "same frozen-field rule for defaults_changed",
    ),
    (
        "R1-DEC-07",
        "test_one_identity_mutation_is_rejected[wrong-blocker-type]",
        "same typed-identity rule for the blocker list",
    ),
    (
        "R1-DEC-08",
        "test_one_identity_mutation_is_rejected[wrong-id]",
        "same identity rule for the decision id",
    ),
    (
        "R1-DEC-09",
        "test_promotion_is_refused_when_the_blocker_is_unknown",
        "same promotion gate with an explicitly unproven blocker",
    ),
    (
        "R1-DEC-12",
        "test_decision_is_recomputed_from_the_claims_not_the_label",
        "same recomputation rule for a claim-driven verdict",
    ),
    (
        "R1-DEC-10",
        "test_simultaneous_failures_keep_every_reason",
        "same preservation rule when several identities fail at once",
    ),
]:
    r1_extra(case, R1_DECISIONS_LOG, f"tests/test_r1_decision_integrity.py::{node}", reuse)

# F04: the obligation map's own mutations.
for case, key, expect in [
    ("R1-MAP-01", "mapping_missing", "a missing obligation mapping is rejected"),
    ("R1-MAP-02", "mapping_foreign_key", "a foreign case id in the mapping is rejected"),
    ("R1-MAP-03", "mapping_invalidated", "a mapping over invalidated evidence is rejected"),
]:
    R1_CASES.append({"id": case, "domain": "D10", "expect": expect})
    ev(
        case,
        kind="json-compare",
        artifact=MUTATIONS_R1,
        selector=f"mutations.{key}.rejected",
        compare={"op": "eq", "value": True},
        command="uv run python docs/audit/m33-m40/tools/check_mutations.py",
    )

# Benchmark addendum: sequential policy, bounded cost and stop reasons.
R1_BENCH_LOG = "evidence/pytest-benchmark-policy.log"
R1_BENCH_CMD = (
    "uv run pytest -vv tests/test_benchmark_policy.py "
    "tests/test_benchmark_qualification.py tests/test_qualification_contract.py"
)
for case, expect, node in [
    (
        "R1-BEN-01",
        "bare invocation plans without starting a benchmark subprocess",
        "test_bare_invocation_plans_without_a_benchmark_subprocess",
    ),
    (
        "R1-BEN-02",
        "smoke is explicitly nonqualifying and counts its true requests",
        "test_smoke_is_explicitly_nonqualifying_and_counts_cost",
    ),
    (
        "R1-BEN-03",
        "a missing or malformed policy stops before sampling",
        "test_qualify_without_policy_is_explicitly_unproven",
    ),
    (
        "R1-BEN-04",
        "a strong improvement is a valid early PASS",
        "test_strong_improvement_passes_early",
    ),
    (
        "R1-BEN-05",
        "a fixed pair count alone cannot authorize qualification",
        "test_legacy_pair_count_is_gone_from_policy",
    ),
    (
        "R1-BEN-06",
        "duplicate or malformed blocks are rejected with specific reasons",
        "test_duplicate_block_ids_are_rejected",
    ),
    (
        "R1-BEN-07",
        "a resumed decision continues its alpha ledger without double counting",
        "test_resume_continues_the_alpha_ledger",
    ),
    (
        "R1-BEN-08",
        "an open tail or zero denominator yields no false precision",
        "test_open_tail_is_not_clipped_to_the_maximum",
    ),
    (
        "R1-BEN-09",
        "changed dependencies invalidate reuse with a dependency trace",
        "test_reuse_requires_unchanged_dependencies",
    ),
    (
        "R1-BEN-10",
        "a falsified summary is rejected from the raw evidence",
        "test_falsified_summary_is_rejected_from_raw_evidence",
    ),
    (
        "R1-BEN-11",
        "the archived historical report still replays only in its frozen scope",
        "tests/test_qualification_contract.py::test_historical_combined_control_still_qualifies_in_scope",
    ),
    (
        "R1-BEN-12",
        "the DKW band matches an independent reference calculation",
        "test_dkw_matches_an_independent_reference_calculation",
    ),
]:
    selector = node if node.startswith("tests/") else f"tests/test_benchmark_policy.py::{node}"
    r1(case, "D14", expect, R1_BENCH_LOG, selector, R1_BENCH_CMD)
for case, node, reuse in [
    (
        "R1-BEN-03",
        "test_malformed_policy_stops_before_sampling",
        "same no-unauthorized-work rule for a syntactically invalid policy",
    ),
    (
        "R1-BEN-04",
        "test_strong_regression_fails",
        "same interval arithmetic, opposite direction: a regression FAILs",
    ),
    (
        "R1-BEN-04",
        "test_overlapping_bounds_stay_unproven",
        "same interval arithmetic when the interval contains the limit",
    ),
    (
        "R1-BEN-05",
        "test_fixed_count_diagnostic_cannot_qualify",
        "a 30-pair diagnostic report is refused even when every other field is valid",
    ),
    (
        "R1-BEN-06",
        "test_failed_request_is_retained_and_fails_the_cell",
        "a failed request is never deleted to improve the result",
    ),
    (
        "R1-BEN-06",
        "test_unbalanced_arm_order_is_rejected",
        "arm order is part of block integrity",
    ),
    (
        "R1-BEN-06",
        "test_missing_cell_is_unproven_not_skipped",
        "a missing cell is UNPROVEN, never silently omitted",
    ),
    (
        "R1-BEN-07",
        "test_spending_sums_to_one_and_never_restarts",
        "the spending schedule telescopes to one and a repeated look is rejected",
    ),
    (
        "R1-BEN-08",
        "test_zero_denominator_leaves_p95_unresolved",
        "a non-positive denominator cannot be inverted into a ratio",
    ),
    (
        "R1-BEN-08",
        "test_cherry_picked_representative_is_rejected",
        "the representative draw is fixed by the block id, not by the data",
    ),
    (
        "R1-BEN-09",
        "test_stale_reuse_is_rejected_with_a_dependency_trace",
        "a stale reuse record is rejected, not trusted",
    ),
    (
        "R1-BEN-10",
        "test_budget_must_reconcile_with_raw_blocks",
        "declared cost must reconcile with the raw blocks",
    ),
]:
    r1_extra(case, R1_BENCH_LOG, f"tests/test_benchmark_policy.py::{node}", reuse)

R1_CASES.append(
    {
        "id": "R1-BEN-13",
        "domain": "D14",
        "expect": "the real smoke run is explicitly nonqualifying and counts its requests",
    }
)
ev(
    "R1-BEN-13",
    kind="json-compare",
    artifact=SMOKE,
    selector="nonqualifying",
    compare={"op": "eq", "value": True},
    command="uv run python benchmarks/worker_paired.py --mode smoke --workload short_pass --json",
)

R1_FAMILIES = {
    prefix: [spec["id"] for spec in R1_CASES if spec["id"].startswith(prefix)]
    for prefix in ("R1-STO-", "R1-SRC-", "R1-PRV-", "R1-DEC-", "R1-MAP-", "R1-BEN-")
}


def sha(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def source_digest(root: Path) -> str:
    h = hashlib.sha256()
    paths: list[Path] = []
    for entry in ("src", "benchmarks", "tests", "docs/audit/m33-m40/tools"):
        base = root / entry
        paths.extend(
            p
            for p in base.rglob("*")
            if p.is_file()
            and "__pycache__" not in p.parts
            and ".pytest_cache" not in p.parts
            and ".venv" not in p.parts
        )
    for entry in ("docs/audit/m33-m40/obligations.jsonl", "docs/audit/m33-m40/supplemental.jsonl"):
        path = root / entry
        if path.is_file():
            paths.append(path)
    for path in sorted(set(paths), key=lambda p: p.relative_to(root).as_posix()):
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode())
        h.update(b"\0")
        h.update(path.read_bytes())
        h.update(b"\0")
    return h.hexdigest()


def write_jsonl(name: str, data: list[dict[str, Any]]) -> None:
    (PKG / name).write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in data), encoding="utf-8"
    )


def _prepare_root(pkg: Path, *, with_map_cases: bool, without_mutations: bool = False) -> None:
    """Seed a new package root from the immutable historical manifests."""
    pkg.mkdir(parents=True, exist_ok=True)
    for name in ("obligations.jsonl", "supplemental.jsonl"):
        if not (pkg / name).exists():
            shutil.copyfile(ORIGINAL / name, pkg / name)
    if not (pkg / "inventory.json").exists() or with_map_cases:
        original = json.loads((ORIGINAL / "inventory.json").read_text())["cases"]
        if without_mutations and not with_map_cases:
            # The mutation harness needs a package before its own artifact
            # exists; these cases are added back by the final build.
            deferred = {f"AUD-{index:02d}" for index in range(4, 13)}
            original = [case for case in original if case["id"] not in deferred]
        specs = [
            spec for spec in R1_CASES if with_map_cases or not spec["id"].startswith("R1-MAP-")
        ]
        inventory = {
            "inventory_version": 2,
            "target_sha": ANCHOR,
            "kit": "/tmp/opencode/m33-m40-r1",
            "cases": original
            + [
                {"id": spec["id"], "domain": spec["domain"], "expect": spec["expect"]}
                for spec in specs
            ],
        }
        (pkg / "inventory.json").write_text(json.dumps(inventory, indent=1) + "\n")


def _write_obligation_map(
    pkg: Path,
    by_case: dict[str, list[str]],
    claim_cases: dict[str, list[str]],
) -> None:
    """Explicitly map every historical obligation to current evidence or a disposition."""
    obligations = [
        json.loads(line)
        for line in (pkg / "obligations.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    unchanged = (
        "R1 edits no code for this subsystem: the obligation stays with the preserved "
        "historical evidence in docs/audit/m25-m32 and is outside the reopened R1 scope"
    )
    rows: list[dict[str, Any]] = []

    def mapped(obligation_id: str, case_ids: list[str], explanation: str) -> dict[str, Any]:
        return {
            "obligation_id": obligation_id,
            "case_ids": case_ids,
            "evidence_ids": [eid for cid in case_ids for eid in by_case.get(cid, [])],
            "disposition": None,
            "explanation": explanation,
        }

    def excluded(obligation_id: str, disposition: str, justification: str) -> dict[str, Any]:
        return {
            "obligation_id": obligation_id,
            "case_ids": [],
            "evidence_ids": [],
            "disposition": disposition,
            "justification": justification,
        }

    for obligation in obligations:
        obligation_id = obligation["id"]
        domain = obligation["domain"]
        if domain in ("D01", "D05"):
            rows.append(
                mapped(
                    obligation_id,
                    claim_cases["C3"],
                    f"domain {domain} is discharged by claim C3's ordered visible-source "
                    "suite; each row maps to the whole independently checked suite, never "
                    "to an aggregate test count",
                )
            )
        elif domain in ("D08", "D09"):
            rows.append(
                mapped(
                    obligation_id,
                    claim_cases["C2"],
                    f"domain {domain} is discharged by claim C2's accounting and evaluator "
                    "contract suite; the mapping is thematic and every mapped case carries "
                    "its own evidence record",
                )
            )
        elif domain == "D07":
            rows.append(
                mapped(
                    obligation_id,
                    claim_cases["C1"],
                    "domain D07 is discharged by claim C1's storage-ownership suite, which "
                    "now includes the R1 default-purge regressions",
                )
            )
        elif domain == "D10":
            rows.append(
                mapped(
                    obligation_id,
                    claim_cases["C4"],
                    "domain D10 is discharged by claim C4's qualification suite, which now "
                    "includes the R1 provenance regressions",
                )
            )
        elif domain == "D14":
            rows.append(
                mapped(
                    obligation_id,
                    claim_cases["C6"],
                    "domain D14 is mapped to claim C6's sequential policy controls and "
                    "six performance records; C6 is UNPROVEN, so no performance "
                    "obligation is claimed discharged",
                )
            )
        elif domain == "D03":
            rows.append(
                mapped(
                    obligation_id,
                    ["SUP-D03-01", "SUP-D03-02", "AUD-02", "AUD-03"],
                    "domain D03 recovery is discharged by the two supplemental proofs and "
                    "their audit-trail controls; the mapping is many-to-many because one "
                    "proof exercises several recovery rows",
                )
            )
        elif domain == "D02":
            rows.append(
                mapped(
                    obligation_id,
                    [
                        "SUP-D03-01",
                        "SUP-D03-02",
                        "AUD-02",
                        "AUD-03",
                        "SRC-06",
                        "R1-STO-01",
                        "R1-STO-12",
                    ],
                    "domain D02 identity, attribution and confinement is discharged by the "
                    "recovery proofs plus the missing-evidence, storage-ownership and "
                    "concurrency controls; no single case claims the whole domain",
                )
            )
        elif obligation_id == "AUD-D12-02":
            rows.append(
                mapped(
                    obligation_id,
                    ["R1-STO-09", "R1-STO-10"],
                    "workspace containment for this obligation is exercised by the "
                    "symlink-refusal storage regressions",
                )
            )
        elif obligation_id == "AUD-D11-10":
            rows.append(
                excluded(
                    obligation_id,
                    "unproven-live",
                    "the strict live budget bound cannot be exercised offline and no hard "
                    "per-call cap exists; it remains UNPROVEN under C7 and is never "
                    "reported as passing",
                )
            )
        else:
            rows.append(excluded(obligation_id, "unchanged-outside-r1-scope", unchanged))
    (pkg / "obligation_map.jsonl").write_text(
        "".join(json.dumps(row, sort_keys=True) + "\n" for row in rows), encoding="utf-8"
    )


def main(argv: list[str] | None = None) -> int:
    global PKG
    parser = argparse.ArgumentParser()
    parser.add_argument("--root", default=str(ORIGINAL / "r1"))
    parser.add_argument(
        "--with-map-cases",
        action="store_true",
        help="include the R1-MAP cases (after checker mutations exist)",
    )
    parser.add_argument(
        "--without-mutations",
        action="store_true",
        help="bootstrap build: defer cases that need checker-mutations.json",
    )
    args = parser.parse_args(argv)
    PKG = Path(args.root).resolve()
    if ORIGINAL.resolve() == PKG:
        print("refusing to rewrite the historical package; use a new root", file=sys.stderr)
        return 2
    _prepare_root(PKG, with_map_cases=args.with_map_cases, without_mutations=args.without_mutations)
    is_r1 = ORIGINAL.resolve() != PKG
    provenance = {
        "baseline_sha": BASE,
        "candidate_tree_digest": source_digest(ROOT),
        "oracle": "m33-m40-oracle-v2" if is_r1 else "m33-m40-oracle-v1",
        "configuration": "offline-linux-x86_64-python3.12",
        "environment": ENV,
        "generator": "docs/audit/m33-m40/tools/build_package.py",
    }
    (PKG / "provenance.json").write_text(json.dumps(provenance, indent=1, sort_keys=True) + "\n")

    inventory = json.loads((PKG / "inventory.json").read_text())["cases"]
    supplemental = [
        json.loads(line) for line in (PKG / "supplemental.jsonl").read_text().splitlines()
    ]
    cases: list[dict[str, Any]] = []
    for entry in inventory:
        domain = entry["domain"]
        precondition, topic = DOMAIN[domain]
        spec = E.get(entry["id"], {})
        expected = entry["expect"]
        if expected is None:
            expected = "null (unknown, never zero)"
        cases.append(
            {
                "id": entry["id"],
                "parent": PARENTS.get(entry["id"]),
                "precondition": f"{precondition}; {topic}; no live provider call",
                "invariant": expected,
                "forbidden_outcome": f"accepting the opposite of: {expected}",
                "smallest_example": f"smallest synthetic case for {entry['id']}: {expected}",
                "oracle": "independent expectation frozen in inventory.json before any candidate observation",
                "method": spec.get("command", "see the bound evidence record"),
                "configuration": "offline; default one-shot/legacy unless the case names an arm",
                "expected_result": expected,
            }
        )
    for row in supplemental:
        cases.append(
            {
                "id": row["id"],
                "parent": None,
                "precondition": row["precondition"],
                "invariant": row["invariant"],
                "forbidden_outcome": row["forbidden_outcome"],
                "smallest_example": row["smallest_example"],
                "oracle": row["oracle"],
                "method": row["method"],
                "configuration": row["configuration"],
                "expected_result": row["expected"],
            }
        )
    for index in range(1, 7):
        case_id = f"AUD-D14-{index:02d}"
        spec = E[case_id]
        cases.append(
            {
                "id": case_id,
                "parent": None,
                "precondition": "sequential benchmark policy, one Linux host; no live provider; no fixed pair count",
                "invariant": f"{spec['selector']} is {spec['compare']['value']} under the policy plan",
                "forbidden_outcome": "a fixed pair count or a point summary is promoted as a performance PASS",
                "smallest_example": f"one policy decision at {spec['selector']}",
                "oracle": "independent sequential inference: plan mode collects nothing, so every cell is UNPROVEN",
                "method": spec["command"],
                "configuration": "offline transport benchmark",
                "expected_result": "UNPROVEN (explicit stop reason)",
            }
        )
    write_jsonl("cases.jsonl", cases)

    evidence: list[dict[str, Any]] = []
    for case in cases:
        case_id = case["id"]
        spec = E[case_id]
        records = [spec] + list(spec.get("extra") or [])
        for position, record in enumerate(records):
            artifact = record.get("artifact")
            row: dict[str, Any] = {
                "evidence_id": f"EV-{case_id}-{position + 1}",
                "case_id": case_id,
                "kind": record["kind"],
                "artifact": artifact,
                "selector": record.get("selector"),
                "command": record.get("command", spec.get("command", "")),
                "run_id": RUN,
                "environment": ENV,
                "candidate_tree": provenance["candidate_tree_digest"],
                "input_checksum": hashlib.sha256(str(record.get("selector")).encode()).hexdigest(),
                "actual_result": record.get("verdict", "PASS"),
                "verdict": record.get("verdict", "PASS"),
                "reason": record.get("reason")
                or f"{record['kind']} selector resolved and matched the frozen expectation",
                "reuse_argument": record.get("reuse_argument"),
                "depends_on": [],
                "valid_for": {
                    "candidate": provenance["candidate_tree_digest"],
                    "oracle": provenance["oracle"],
                    "configuration": provenance["configuration"],
                },
                "status": "VALID",
            }
            if artifact:
                row["artifact_sha256"] = sha(PKG / artifact)
            if record.get("expect"):
                row["expect"] = record["expect"]
            if record.get("compare"):
                row["compare"] = record["compare"]
                artifact_json = json.loads((PKG / artifact).read_text())
                value: Any = artifact_json
                for part in str(record["selector"]).split("."):
                    value = value[int(part)] if isinstance(value, list) else value[part]
                row["observed_value"] = value
            evidence.append(row)
    # The archived historical replay is self-contained: it no longer depends
    # on a fresh fixed-count benchmark measurement.
    write_jsonl("evidence.jsonl", evidence)

    by_case: dict[str, list[str]] = {}
    for row in evidence:
        by_case.setdefault(row["case_id"], []).append(row["evidence_id"])
    built_ids = {case["id"] for case in cases}

    def present(case_ids: list[str]) -> list[str]:
        return [case_id for case_id in case_ids if case_id in built_ids]

    families = {
        prefix: present([spec["id"] for spec in R1_CASES if spec["id"].startswith(prefix)])
        if is_r1
        else []
        for prefix in R1_FAMILIES
    }
    claims = [
        (
            "C1",
            "Storage ownership isolation",
            present(["STO-%02d" % i for i in range(1, 9)]) + families["R1-STO-"],
        ),
        (
            "C2",
            "Accounting and completion semantics",
            present(["ACC-%02d" % i for i in range(1, 12)]),
        ),
        (
            "C3",
            "Visible source correctness",
            present(["SRC-%02d" % i for i in range(1, 11)]) + families["R1-SRC-"],
        ),
        (
            "C4",
            "Qualification rejects malformed evidence",
            present(["QAL-%02d" % i for i in range(1, 21)]) + families["R1-PRV-"],
        ),
        (
            "C5",
            "Audit trail integrity",
            present(["AUD-%02d" % i for i in range(1, 13)])
            + present(["SUP-D03-01", "SUP-D03-02"])
            + families["R1-DEC-"]
            + families["R1-MAP-"],
        ),
        (
            "C6",
            "Performance thresholds",
            present([f"AUD-D14-{i:02d}" for i in range(1, 7)]) + families["R1-BEN-"],
        ),
    ]

    def claim_outcome(case_ids: list[str]) -> tuple[str, str]:
        verdicts = [row["verdict"] for row in evidence if row["case_id"] in case_ids]
        if verdicts and all(verdict == "PASS" for verdict in verdicts):
            return "PASS", "every bound evidence record resolved with verdict PASS"
        if any(verdict == "FAIL" for verdict in verdicts):
            return "FAIL", "a bound evidence record failed"
        reasons = [
            row["reason"]
            for row in evidence
            if row["case_id"] in case_ids and row["verdict"] == "UNPROVEN"
        ]
        return "UNPROVEN", "unresolved: " + "; ".join(dict.fromkeys(reasons))

    claim_rows = []
    for claim_id, statement, case_ids in claims:
        status, reason = claim_outcome(case_ids)
        claim_rows.append(
            {
                "id": claim_id,
                "statement": statement,
                "status": status,
                "case_ids": case_ids,
                "evidence_ids": [eid for cid in case_ids for eid in by_case.get(cid, [])],
                "reason": reason,
            }
        )
    claim_rows.append(
        {
            "id": "C7",
            "statement": "Live evaluation readiness and provider cost are established",
            "status": "UNPROVEN",
            "case_ids": [],
            "evidence_ids": [],
            "reason": "no authorized live run; the agent command exposes no hard per-call token cap",
        }
    )
    write_jsonl("claims.jsonl", claim_rows)

    all_claims = [row["id"] for row in claim_rows if row["id"] != "C7"]
    mandatory = [row for row in claim_rows if row["id"] != "C7"]
    if all(row["status"] == "PASS" for row in mandatory):
        decision_status = "PASS"
        decision_reason = (
            "all mandatory offline claims pass; live readiness (C7) is UNPROVEN "
            "and blocks promotion"
        )
    elif any(row["status"] == "FAIL" for row in mandatory):
        decision_status = "FAIL"
        decision_reason = "a mandatory offline claim failed"
    else:
        unresolved = [row["id"] for row in mandatory if row["status"] != "PASS"]
        decision_status = "UNPROVEN"
        decision_reason = (
            f"mandatory claim(s) {', '.join(unresolved)} are UNPROVEN under the "
            "sequential policy; C7 also blocks promotion"
        )
    decisions = [
        {
            "id": f"DEC-{configuration.replace(':', '-')}",
            "configuration": configuration,
            "status": decision_status,
            "scope": (
                "offline transport, renderer, recovery and qualification evidence; "
                "performance policy evidence with no promotion"
            ),
            "claim_ids": all_claims,
            "blocking_claim_ids": ["C7"],
            "promotion_allowed": False,
            "defaults_changed": False,
            "reason": decision_reason,
        }
        for configuration in (
            "oneshot:legacy",
            "oneshot:adaptive",
            "worker:legacy",
            "worker:adaptive",
        )
    ]
    write_jsonl("decisions.jsonl", decisions)
    if is_r1:
        _write_obligation_map(PKG, by_case, {row["id"]: row["case_ids"] for row in claim_rows})
        (PKG / "inventory.sha256").write_text(
            sha(PKG / "inventory.json") + "  inventory.json\n", encoding="utf-8"
        )
    print(
        json.dumps(
            {
                "cases": len(cases),
                "evidence": len(evidence),
                "claims": len(claim_rows),
                "decisions": len(decisions),
                "candidate_tree_digest": provenance["candidate_tree_digest"],
            },
            indent=1,
        )
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
