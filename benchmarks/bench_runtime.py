"""Repeatable runtime benchmarks (pyperf) for indexing/context paths.

    uv run python benchmarks/bench_runtime.py --values baseline.json

Workloads run against a deterministic generated tree (120 files). Cold index
uses a fresh copy of the tree per repetition; warm index/context reuse it.
"""

from __future__ import annotations

import shutil
import tempfile
from pathlib import Path

import pyperf

from terse.application import TerseService

FILES = 120


def build_tree(root: Path) -> None:
    for i in range(FILES):
        body = "".join(
            f"def fn_{i}_{j}(x):\n    return x + {j}  # unique_token_{j}\n" for j in range(12)
        )
        (root / f"mod_{i:03d}.py").write_text(body)


def main() -> None:
    runner = pyperf.Runner()
    runner.parse_args()

    def bench_index_cold() -> None:
        tmp = Path(tempfile.mkdtemp(prefix="terse-bench-"))
        try:
            build_tree(tmp)
            TerseService(tmp).index()
        finally:
            shutil.rmtree(tmp, ignore_errors=True)

    warm_root = Path(tempfile.mkdtemp(prefix="terse-bench-warm-"))
    build_tree(warm_root)
    warm_svc = TerseService(warm_root)
    warm_svc.index()

    def bench_index_warm() -> None:
        warm_svc.index()

    def bench_context_lexical() -> None:
        warm_svc.build_context(query="unique_token_7")

    def bench_context_anchor() -> None:
        warm_svc.build_context(anchors=("fn_042_3",))

    try:
        runner.bench_func("index_cold", bench_index_cold)
        runner.bench_func("index_warm", bench_index_warm)
        runner.bench_func("context_lexical", bench_context_lexical)
        runner.bench_func("context_anchor", bench_context_anchor)
    finally:
        shutil.rmtree(warm_root, ignore_errors=True)


if __name__ == "__main__":
    main()
