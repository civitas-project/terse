#!/usr/bin/env python3
"""Direct proof of the two supplemental M38 cases (offline, synthetic).

SUP-D03-01: a pass-through result proves identity by its own bytes and needs
no retained blob, while a transformed result keeps exact recovery.
SUP-D03-02: every prior version stays recoverable after intervening edits.

Run from the repository root:
    uv run python docs/audit/m33-m40/tools/prove_supplemental.py
"""

from __future__ import annotations

import hashlib
import json
import tempfile
from pathlib import Path

from terse.application import TerseService
from terse.core.information import authorization_policy_for
from terse.discovery import discover


def _pass_through_proof(work: Path) -> dict[str, object]:
    service = TerseService(work)
    original = "plain pass-through line\nsecond line\n"
    payload = {
        "tool": "bash",
        "command": "cat notes.txt",
        "output": original,
        "status": "success",
        "exit_code": 0,
        "snapshot_original": False,
    }
    result = service.filter_tool_output(payload)
    no_blob = "recover_ref" not in result or not result.get("recover_ref")
    identity = result.get("output") == original
    # A result that does change must keep an exact recovery path.
    changed_input = (
        "tests/test_pad.py .....\n" * 40
        + "FAILED tests/test_a.py::test_alloc - assert 112 == 128\n"
        + "E       assert 112 == 128\n"
    )
    changed = service.filter_tool_output(
        dict(payload, output=changed_input, command="cat pytest.log", snapshot_original=True)
    )
    recover_ref = changed.get("recover_ref")
    recovered = service.recover(recover_ref) if recover_ref else None
    return {
        "pass_action": result.get("action"),
        "pass_no_blob": bool(no_blob),
        "pass_identity": bool(identity),
        "pass_digest": hashlib.sha256(original.encode()).hexdigest(),
        "transform_action": changed.get("action"),
        "transform_has_blob": bool(recover_ref),
        "transform_exact_recovery": bool(
            recovered is not None
            and recovered.status == "ok"
            and recovered.data == changed_input.encode()
        ),
    }


def _version_proof(work: Path) -> dict[str, object]:
    service = TerseService(work, snapshot_blobs=True)
    path = work / "a.py"
    contents = [
        "def value():\n    return 1\n",
        "def value():\n    return 2\n",
        "def value():\n    return 3\n",
    ]
    records: list[dict[str, object]] = []
    ref = ""
    for edit, text in enumerate(contents):
        path.write_text(text)
        service.index()
        source = service.source_ref("a.py")
        assert source is not None
        ref = source.ref_id
        records.append(
            {
                "edit": edit,
                "version": source.version_digest,
                "live_digest": hashlib.sha256(text.encode()).hexdigest(),
            }
        )
    # Two further edits after the versions were recorded.
    for text in ("# unrelated\n" + contents[-1], "# another\n" + contents[-1]):
        path.write_text(text)
        service.index()
    recovered: list[dict[str, object]] = []
    for record in records:
        result = service.recover(ref, expected_version=str(record["version"]))
        recovered.append(
            {
                "edit": record["edit"],
                "status": result.status,
                "exact": bool(
                    result.status == "ok"
                    and result.data is not None
                    and result.data == contents[int(record["edit"])].encode()
                ),
            }
        )
    return {
        "ref_stable": len({r["version"] for r in records}) == len(records),
        "versions": recovered,
        "all_exact": all(bool(r["exact"]) for r in recovered),
        "intervening_edits": 2,
    }


def main() -> int:
    with tempfile.TemporaryDirectory(prefix="terse-supplemental-") as temp:
        root = Path(temp)
        workspace = root / "ws"
        workspace.mkdir()
        (workspace / "notes.txt").write_text("plain pass-through line\nsecond line\n")
        (workspace / "a.py").write_text("def value():\n    return 1\n")
        discover(workspace, authorization_policy_for(workspace))
        proof = {
            "pass_through": _pass_through_proof(workspace),
            "prior_versions": _version_proof(workspace),
        }
    print(json.dumps(proof, indent=1, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
