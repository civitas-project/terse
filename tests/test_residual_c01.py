"""C01: workflow-level env must not reference the matrix context."""

from __future__ import annotations

from pathlib import Path


def test_c01_uv_python_is_scoped_to_the_verify_job() -> None:
    workflow = Path(__file__).resolve().parents[1] / ".github" / "workflows" / "verify.yml"
    text = workflow.read_text(encoding="utf-8")
    before_jobs, _, jobs = text.partition("\njobs:")
    assert before_jobs and jobs
    # matrix.* is unavailable in workflow-level env (remote run 48204814445).
    assert "matrix.python-version" not in before_jobs
    assert "UV_PYTHON: ${{ matrix.python-version }}" in jobs
    # Bun stays pinned and bridge tests stay in the pipeline.
    assert "bun-version: 1.4.5" in jobs
    assert "tests/test_opencode_bridge.py" in jobs
