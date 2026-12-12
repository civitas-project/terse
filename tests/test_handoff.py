"""Scoped handoff: evidence transfer only, no scheduling (ARCH §7.3)."""

import pytest

from terse.application import DeniedError, TerseService


def make_ws(tmp_path):
    ws = tmp_path / "ws"
    (ws / "pkg").mkdir(parents=True)
    (ws / "pkg" / "a.py").write_text("def allocate(n):\n    return n\n" + "# pad\n" * 40)
    (ws / "other.py").write_text("def other():\n    return 1\n" + "# pad\n" * 40)
    return ws


def test_recipient_outside_workspace_denied(tmp_path) -> None:
    svc = TerseService(make_ws(tmp_path))
    with pytest.raises(DeniedError):
        svc.build_handoff(objective="ctx", recipient_root=tmp_path)


def test_handoff_scoped_to_recipient_subdir(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    handoff = svc.build_handoff(
        objective="allocate work", recipient_root=ws / "pkg", anchors=("allocate",)
    )
    rels = [r["relpath"] for r in handoff["refs"]]
    assert rels == ["pkg/a.py"]
    assert "allocate work" in handoff["text"]


def test_handoff_carries_versions_and_no_scheduling(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    handoff = svc.build_handoff(objective="x", recipient_root=ws, anchors=("allocate",))
    assert handoff["refs"]
    assert all(r["version"] for r in handoff["refs"])
    for forbidden in ("spawn", "schedule", "step_limit", "agent_id"):
        assert forbidden not in handoff
        assert forbidden not in handoff["text"].lower()


def test_handoff_revalidates_stale_sources(tmp_path) -> None:
    ws = make_ws(tmp_path)
    svc = TerseService(ws)
    svc.index()
    before = svc.source_ref("pkg/a.py")
    assert before is not None
    (ws / "pkg" / "a.py").write_text("def allocate(n):\n    return n + 1\n" + "# pad\n" * 40)
    handoff = svc.build_handoff(objective="x", recipient_root=ws, anchors=("allocate",))
    after = svc.source_ref("pkg/a.py")
    assert after is not None
    assert handoff["refs"][0]["version"] == after.version_digest != before.version_digest
