"""Offline ablation/baseline runner (M0.4, M5.4, M7.3 offline part).

Deterministic fixture workloads compare a native full-dump against Terse
context bundles. Byte counts and token *estimates* are reported as such;
this runner never claims measured task-level token savings. Controlled live
evaluation (AC-14) requires an authorized harness run and stays separate.
"""

from __future__ import annotations

import argparse
import json
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "src"))

from terse.application import TerseService  # noqa: E402
from terse.core.context import Fidelity, render_text  # noqa: E402
from terse.core.evaluation import estimate_from_bytes  # noqa: E402

FIXTURE_FILES: dict[str, str] = {
    "src/store.py": '''
def allocate(size):
    """Allocate a buffer of the given size."""
    return _allocate(size)


def _allocate(size):
    return bytes(size)


def release(buffer):
    return len(buffer)
'''
    + "# filler\n" * 120,
    "docs/notes.md": "# Notes\n\nThe allocator buffer lifecycle is described here.\n"
    + "filler line\n" * 120,
}

TASKS = [
    {
        "id": "symbol-exact",
        "anchors": ("allocate",),
        "expect": ("def allocate",),
    },
    {
        "id": "lexical-buffer",
        "query": "buffer",
        "expect": ("buffer",),
    },
]


def build_fixture(root: Path) -> None:
    for rel, content in FIXTURE_FILES.items():
        path = root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)


def run_offline_evaluation(work_root: Path) -> dict[str, object]:
    build_fixture(work_root)
    service = TerseService(work_root)
    service.index()
    native_bytes = sum(len((work_root / rel).read_bytes()) for rel in FIXTURE_FILES)
    task_reports: list[dict[str, object]] = []
    for task in TASKS:
        bundle = service.build_context(
            query=str(task.get("query", "")),
            anchors=tuple(task.get("anchors", ())),
            fidelity=Fidelity.L3,
        )
        rendered = render_text(bundle)
        terse_bytes = len(rendered.encode("utf-8"))
        oracle_pass = all(needle in rendered for needle in task.get("expect", ())) and bool(
            bundle.items
        )
        task_reports.append(
            {
                "id": task["id"],
                "oracle_pass": oracle_pass,
                "native_bytes": native_bytes,
                "terse_bytes": terse_bytes,
                "byte_ratio": round(terse_bytes / native_bytes, 4) if native_bytes else None,
                "estimated_tokens_native": estimate_from_bytes(native_bytes).__dict__,
                "estimated_tokens_terse": estimate_from_bytes(terse_bytes).__dict__,
                "sufficiency": bundle.sufficiency.value,
            }
        )
    return {
        "schema": 1,
        "kind": "offline-ablation",
        "token_evidence": "estimated-not-measured",
        "tasks": task_reports,
        "conclusion": (
            "Offline byte ablation with oracle checks only. Byte reduction and "
            "estimated tokens are not task-level token savings; no AC-14 claim."
        ),
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Terse offline ablation runner")
    parser.add_argument(
        "--output",
        default=str(Path(__file__).resolve().parent / "results" / "offline-latest.json"),
    )
    args = parser.parse_args(argv)
    with tempfile.TemporaryDirectory(prefix="terse-baseline-") as tmp:
        report = run_offline_evaluation(Path(tmp))
    output = Path(args.output)
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_text(json.dumps(report, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    print(f"wrote {output}")
    return 0 if all(t["oracle_pass"] for t in report["tasks"]) else 1  # type: ignore[index]


if __name__ == "__main__":
    raise SystemExit(main())
