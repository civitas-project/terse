#!/bin/sh
# Replay entry point for the TERSE M25-M32 audit package.
#
# Runs only offline checks. It never sets TERSE_LIVE_EVAL and never contacts a
# provider. Long benchmarks are opt-in so a quick replay stays cheap.
set -eu
cd "$(dirname "$0")/../../.."

unset TERSE_LIVE_EVAL

echo "== static =="
uv lock --check
uv run ruff check .
uv run ruff format --check .
uv run mypy --strict src/terse

echo "== focused audit tests =="
uv run pytest -q \
  tests/test_adaptive_live_eval.py \
  tests/test_benchmark_qualification.py \
  tests/test_worker_records.py \
  tests/test_worker_protocol.py \
  tests/test_worker_process.py \
  tests/test_cross_layer_acceptance.py \
  tests/test_opencode_bridge.py

echo "== full suite =="
uv run pytest -q -ra

echo "== offline evaluator dry run =="
uv run python benchmarks/adaptive_live_eval.py --dry-run --json >/dev/null

echo "== quick bridge benchmark =="
uv run python benchmarks/worker_paired.py --quick --json >/dev/null

if [ "${TERSE_AUDIT_FULL_BENCH:-0}" = "1" ]; then
  echo "== full 30-pair bridge benchmark =="
  uv run python benchmarks/worker_paired.py --pairs 30 --json >/dev/null
fi

echo "== build =="
uv build --wheel
git diff --check
git status --short
