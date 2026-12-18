#!/bin/sh
# Replay the M33-M40 checks from the candidate checkout.
#
#   sh docs/audit/m33-m40/replay.sh [CHECKOUT]
#
# KIT is the unpacked audit kit (verified by LOCK.sha256) and OUT is a private
# evidence directory outside both trees. No live provider is ever called.
set -u
ROOT=${1:-$(pwd)}
KIT=${KIT:-/tmp/opencode/m33-m40}
OUT=${OUT:-/tmp/opencode/m33-m40/out-replay}
mkdir -p "$OUT"
cd "$ROOT" || exit 1
unset TERSE_LIVE_EVAL PYTHONOPTIMIZE
: > "$OUT/status"

run() {
    name=$1
    shift
    "$@" > "$OUT/$name.out" 2> "$OUT/$name.err"
    code=$?
    echo "$code $name" >> "$OUT/status"
    echo "$code $name"
}

run lock uv lock --check
run ruff uv run ruff check .
run format uv run ruff format --check .
run mypy uv run mypy --strict src/terse
run pytest uv run pytest -q -ra
run pytest313 uv run --python 3.13 pytest -q
run pytest314 uv run --python 3.14 pytest -q
run adaptive_dry_run uv run python benchmarks/adaptive_live_eval.py --dry-run --json
run compiler_microbench uv run python benchmarks/eval_paired.py --compiler-microbench
run worker_quick uv run python benchmarks/worker_paired.py --quick --json
run worker_30 uv run python benchmarks/worker_paired.py --pairs 30 --json
run wheel uv build --wheel
run historical_docs git diff --exit-code 8b984ba5b0a465e9e61fbe1f8e624d813c2c4f38 -- docs/audit/m25-m32/
run diff_check git diff --check
run verify_baseline uv run --locked python "$KIT/verify.py" --baseline
run verify_candidate uv run --locked python "$KIT/verify.py" --candidate
run proof uv run python docs/audit/m33-m40/tools/prove_supplemental.py
run audit_check uv run python docs/audit/m33-m40/tools/check_audit.py --root docs/audit/m33-m40
run audit_mutations uv run python docs/audit/m33-m40/tools/check_mutations.py

echo "status written to $OUT/status"
