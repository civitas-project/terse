"""Hypothesis state machines (directive Phase 3).

Independent reference models track expected bytes/statuses; the service is
checked against them after random operation sequences.
"""

from __future__ import annotations

import hashlib
import shutil
import tempfile
from pathlib import Path

from hypothesis import settings
from hypothesis.stateful import RuleBasedStateMachine, invariant, rule, run_state_machine_as_test
from hypothesis.strategies import binary, sampled_from, text

from terse.application import TerseService
from terse.core.context import Fidelity, Sufficiency, estimate_tokens, render_text

RELS = ["a.py", "b.py", "sub/c.py"]
CONTENT = text(alphabet="abcxyz01 =():#\n", min_size=1, max_size=48)


def _ws() -> Path:
    return Path(tempfile.mkdtemp(prefix="terse-stateful-"))


class SourceLifecycle(RuleBasedStateMachine):
    __test__ = False
    """create/modify/rename/delete/index/retrieve vs reference model."""

    def __init__(self) -> None:
        super().__init__()
        self.root = _ws()
        (self.root / "sub").mkdir()
        self.svc = TerseService(self.root, snapshot_blobs=True)
        self.model: dict[str, bytes] = {}

    def teardown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _path(self, rel: str) -> Path:
        return self.root / rel

    @rule(rel=sampled_from(RELS), data=binary(max_size=64))
    def create_or_modify(self, rel: str, data: bytes) -> None:
        self._path(rel).write_bytes(data)
        self.model[rel] = data

    @rule(rel=sampled_from(RELS))
    def delete(self, rel: str) -> None:
        if rel in self.model:
            self._path(rel).unlink(missing_ok=True)
            del self.model[rel]

    @rule(rel=sampled_from(RELS))
    def index_and_verify(self, rel: str) -> None:
        self.svc.index()
        if rel in self.model:
            ref = self.svc.source_ref(rel)
            assert ref is not None, rel
            assert ref.version_digest == hashlib.sha256(self.model[rel]).hexdigest()
            res = self.svc.recover(ref.ref_id)
            assert res.status == "ok"
            assert res.data == self.model[rel]
        else:
            assert self.svc.source_ref(rel) is None

    @invariant()
    def store_coherent_after_index(self) -> None:
        # Whatever the last index published must match the bytes it read;
        # re-indexing must converge the store to the live model exactly.
        self.svc.index()
        refs = {
            s.relpath: s for _, sources, _, _ in [self.svc.store.load_snapshot()] for s in sources
        }
        assert set(refs) == set(self.model)
        for rel, row in refs.items():
            assert row.version_digest == hashlib.sha256(self.model[rel]).hexdigest()


class RecoveryLifecycle(RuleBasedStateMachine):
    __test__ = False
    """retain/recover/invalidate/expire/purge vs reference model."""

    def __init__(self) -> None:
        super().__init__()
        self.root = _ws()
        (self.root / "f.py").write_text("x = 1\n", encoding="utf-8")
        self.clock = [1_000_000.0]
        self.svc = TerseService(self.root, snapshot_blobs=True, now_fn=lambda: self.clock[0])
        self.svc.index()
        self.blobs: dict[str, tuple[bytes, float]] = {}  # recover_ref -> (bytes, expires)

    def teardown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    def _payload(self, tag: int) -> str:
        lines = ["============================= test session starts =============================="]
        lines += [f"pad_{tag}_{i}" for i in range(40)]
        lines += ["FAILED t.py::test_a - assert 1 == 2", "E       assert 1 == 2"]
        lines += ["======================== 1 failed, 9 passed in 0.01s =========================="]
        return "\n".join(lines) + "\n"

    @rule(tag=sampled_from([1, 2, 3]))
    def retain(self, tag: int) -> None:
        out = self._payload(tag)
        result = self.svc.filter_tool_output(
            {
                "tool": "bash",
                "command": "pytest -q",
                "output": out,
                "status": "failure",
                "exit_code": 1,
                "snapshot_original": True,
            }
        )
        if result["recover_ref"] is not None:
            self.blobs[result["recover_ref"]] = (
                out.encode("utf-8"),
                self.clock[0] + 7 * 86_400.0,
            )

    @rule()
    def recover_retained(self) -> None:
        for ref, (data, expires) in list(self.blobs.items()):
            res = self.svc.recover(ref)
            if self.clock[0] < expires:
                assert res.status == "ok", ref
                assert res.data == data
            else:
                assert res.status in {"expired", "unavailable"}, ref

    @rule(days=sampled_from([1, 3, 8]))
    def advance_clock(self, days: int) -> None:
        self.clock[0] += days * 86_400.0

    @rule()
    def direct_blob_consistency(self) -> None:
        # B05: direct blob:<digest> recovery agrees with the tracked
        # ref-bound association while it is valid, and refuses after.
        for ref, (data, expires) in list(self.blobs.items()):
            digest = ref.removeprefix("blob:")
            direct = self.svc.recover(f"blob:{digest}")
            if self.clock[0] < expires:
                assert direct.status == "ok", ref
                assert direct.data == data
            else:
                assert direct.status in {"expired", "unavailable"}, ref
                assert direct.data is None

    @rule()
    def purge(self) -> None:
        self.svc.purge_expired()
        for ref, (_data, expires) in self.blobs.items():
            if self.clock[0] >= expires:
                res = self.svc.recover(ref)
                assert res.status in {"expired", "unavailable"}, ref


_FILES = {
    "alpha.py": (
        "def alpha_fn():\n    return beta_fn()\n"
        "def beta_fn():\n    return 'needle'\n" + "# pad\n" * 40
    ),
    "gamma.py": "def chain_a():\n    return chain_b()\ndef chain_b():\n    return 3\n"
    + "# pad\n" * 40,
}


class ContextCompilation(RuleBasedStateMachine):
    __test__ = False
    """select/expand/admit/render/recover invariants (A01-A03)."""

    def __init__(self) -> None:
        super().__init__()
        self.root = _ws()
        for rel, content in _FILES.items():
            (self.root / rel).write_text(content, encoding="utf-8")
        self.svc = TerseService(self.root)
        self.svc.index()

    def teardown(self) -> None:
        shutil.rmtree(self.root, ignore_errors=True)

    @rule(
        query=sampled_from(["needle", "alpha", "missing_token", "chain", ""]),
        anchor=sampled_from(["alpha_fn", "chain_a", "nope_such", "beta_fn"]),
        budget=sampled_from([None, 50, 200, 10_000]),
        fidelity=sampled_from([Fidelity.AUTO, Fidelity.L1, Fidelity.L3, Fidelity.L4]),
    )
    def compile_and_check(
        self, query: str, anchor: str, budget: int | None, fidelity: Fidelity
    ) -> None:
        bundle = self.svc.build_context(
            query=query, anchors=(anchor,), fidelity=fidelity, budget_tokens=budget
        )
        # Deterministic rendering: identical inputs, identical bytes.
        again = self.svc.build_context(
            query=query, anchors=(anchor,), fidelity=fidelity, budget_tokens=budget
        )
        assert render_text(bundle) == render_text(again)
        # A03/A15: accounted estimate covers both emitted surfaces.
        import json as _json

        assert bundle.used_estimate_tokens == max(
            estimate_tokens(render_text(bundle)),
            estimate_tokens(_json.dumps(bundle.to_dict(), sort_keys=True)),
        )
        if budget is not None and bundle.used_estimate_tokens > budget:
            assert bundle.sufficiency is not Sufficiency.SUFFICIENT
            # B03: over-budget only as an explicit unsatisfiable response,
            # never as a silently oversized bundle.
            assert any("budget-unsatisfiable" in u for u in bundle.unknown)
        if budget is not None and not any("budget-unsatisfiable" in u for u in bundle.unknown):
            assert bundle.used_estimate_tokens <= budget
        # Every span slices the live source bytes exactly.
        for item in bundle.items:
            live = (self.root / item.relpath).read_bytes()
            if item.span is not None:
                assert live[item.span.start : item.span.end].decode("utf-8") == item.body
                assert item.version_digest == hashlib.sha256(live).hexdigest()
            # Recovery of each served ref returns exact current bytes.
            res = self.svc.recover(item.ref_id)
            assert res.status == "ok"
            assert res.data == live

    @rule(
        query=sampled_from(["needle", "alpha", "chain", "beta_fn"]),
        budget=sampled_from([None, 50, 200, 10_000]),
    )
    def query_only_never_sufficient(self, query: str, budget: int | None) -> None:
        # B02: query-only retrieval establishes no semantic coverage claim.
        bundle = self.svc.build_context(query=query, budget_tokens=budget)
        assert bundle.sufficiency is not Sufficiency.SUFFICIENT


def test_source_lifecycle_stateful() -> None:
    run_state_machine_as_test(
        SourceLifecycle,
        settings=settings(max_examples=50, stateful_step_count=20, deadline=None),
    )


def test_recovery_lifecycle_stateful() -> None:
    run_state_machine_as_test(
        RecoveryLifecycle,
        settings=settings(max_examples=40, stateful_step_count=20, deadline=None),
    )


def test_context_compilation_stateful() -> None:
    run_state_machine_as_test(
        ContextCompilation,
        settings=settings(max_examples=60, stateful_step_count=10, deadline=None),
    )
