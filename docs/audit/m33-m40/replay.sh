#!/bin/sh
# Replay the R1 checks without ever mixing baseline and candidate trees.
#
#   sh docs/audit/m33-m40/replay.sh baseline
#   sh docs/audit/m33-m40/replay.sh candidate [CHECKOUT]
#   sh docs/audit/m33-m40/replay.sh all       [CHECKOUT]
#
# Baseline mode runs only in a separate pristine worktree at the historical
# anchor 8b984ba. Candidate mode runs only in the repaired checkout (default:
# the current directory). KIT is the R1 kit (verified by LOCK.sha256) and
# KIT_PREV is its previous M33-M40 kit. OUT is a private evidence directory
# outside both trees. No live provider is ever called.
set -u
MODE=${1:-all}
ROOT=${2:-$(pwd)}
KIT=${KIT:-/tmp/opencode/m33-m40-r1}
KIT_PREV=${KIT_PREV:-$KIT/previous}
HISTORICAL=8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38
ANCHOR=b96aa1af1599d644257ac19230b795d19c6e3a65
BASE_WT=${BASE_WT:-/tmp/opencode/m33-m40-r1/baseline-wt}
OUT=${OUT:-/tmp/opencode/m33-m40-r1/out-replay}
mkdir -p "$OUT" "$(dirname "$BASE_WT")"
unset TERSE_LIVE_EVAL PYTHONOPTIMIZE
: > "$OUT/status"

run() {
    name=$1
    work=$2
    shift 2
    ( cd "$work" && "$@" ) > "$OUT/$name.out" 2> "$OUT/$name.err"
    code=$?
    echo "$code $name" >> "$OUT/status"
    echo "$code $name"
    return 0
}

lock_check() {
    ( cd "$KIT" && sha256sum -c LOCK.sha256 > "$OUT/kit-lock.out" 2>&1 )
    code=$?
    echo "$code kit_lock" >> "$OUT/status"
    echo "$code kit_lock"
}

baseline() {
    if [ ! -e "$BASE_WT/.git" ]; then
        git -C "$ROOT" worktree add --detach "$BASE_WT" "$HISTORICAL" || return 0
    fi
    test "$(git -C "$BASE_WT" rev-parse HEAD)" = "$HISTORICAL" || return 0
    test -z "$(git -C "$BASE_WT" status --porcelain)" || return 0
    lock_check
    run verify_baseline "$BASE_WT" uv run --locked python "$KIT_PREV/verify.py" --baseline
}

prefix_control() {
    PF_WT=${PF_WT:-/tmp/opencode/m33-m40-r1/prefix-wt}
    if [ ! -e "$PF_WT/.git" ]; then
        git -C "$ROOT" worktree add --detach "$PF_WT" "$ANCHOR" || return 0
    fi
    test "$(git -C "$PF_WT" rev-parse HEAD)" = "$ANCHOR" || return 0
    lock_check
    run challenge_before "$PF_WT" uv run --locked python "$KIT/challenge.py"
    run before_cmp "$PF_WT" cmp "$KIT/before.jsonl" "$OUT/challenge_before.out"
}

candidate() {
    cd "$ROOT" || exit 1
    lock_check
    run lock "$ROOT" uv lock --check
    run ruff "$ROOT" uv run ruff check .
    run format "$ROOT" uv run ruff format --check .
    run mypy "$ROOT" uv run mypy --strict src/terse
    run pytest312 "$ROOT" uv run pytest -q -ra
    run pytest313 "$ROOT" uv run --python 3.13 pytest -q -ra
    run pytest314 "$ROOT" uv run --python 3.14 pytest -q -ra
    run adaptive_dry_run "$ROOT" uv run python benchmarks/adaptive_live_eval.py --dry-run --json
    run compiler_microbench "$ROOT" uv run python benchmarks/eval_paired.py --compiler-microbench
    # Performance is evidence-driven: a plan starts no benchmark subprocess,
    # and one explicit smoke comparison checks the wiring. Qualification is
    # never automatic: it needs an explicit request, a validated policy and an
    # available budget, so it is not part of this replay.
    run worker_plan "$ROOT" uv run python benchmarks/worker_paired.py --mode plan --policy docs/audit/m33-m40/r1/benchmark-policy.json --json
    run worker_smoke "$ROOT" uv run python benchmarks/worker_paired.py --mode smoke --workload short_pass --json
    run wheel "$ROOT" uv build --wheel
    run wheel_install "$ROOT" sh -c "rm -rf '$OUT/wheel-venv' && python3 -m venv '$OUT/wheel-venv' && '$OUT/wheel-venv/bin/pip' install --quiet dist/terse-*.whl && '$OUT/wheel-venv/bin/terse' --version && '$OUT/wheel-venv/bin/pip' uninstall -y terse"
    run verify_candidate "$ROOT" uv run --locked python "$KIT_PREV/verify.py" --candidate
    run challenge_after "$ROOT" uv run --locked python "$KIT/challenge.py"
    run diff_check "$ROOT" git diff --check
    run historical_docs "$ROOT" git diff --exit-code "$ANCHOR" -- docs/audit/m25-m32/ docs/audit/m33-m40/evidence/
    run audit_check "$ROOT" uv run python docs/audit/m33-m40/tools/check_audit.py --root docs/audit/m33-m40/r1
    run audit_mutations "$ROOT" uv run python docs/audit/m33-m40/tools/check_mutations.py
}

case "$MODE" in
    baseline) baseline ;;
    prefix) prefix_control ;;
    candidate) candidate ;;
    all) baseline; prefix_control; candidate ;;
    *) echo "usage: replay.sh [baseline|prefix|candidate|all] [CHECKOUT]" >&2; exit 2 ;;
esac

echo "status written to $OUT/status"
