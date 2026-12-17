"""M01 identity-policy regression matrix (plan TERSE_SubQ_Savant_1.4)."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from terse.core.interception import (
    CompilationPolicy,
    SessionCompactionState,
    plan_compilation,
)
from terse.core.protocols import decode_request

OUT = "x" * 699 + "\n"  # 700 bytes, above the 512-byte duplicate threshold


def _call(cid: str, name: str, args: dict[str, Any] | str) -> dict[str, Any]:
    raw = args if isinstance(args, str) else json.dumps(args)
    return {
        "role": "assistant",
        "content": None,
        "tool_calls": [
            {"id": cid, "type": "function", "function": {"name": name, "arguments": raw}}
        ],
    }


def _result(cid: str, output: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": cid, "content": output}


def _conversation(*items: dict[str, Any]):
    payload = {"model": "m", "messages": [{"role": "user", "content": "go"}, *items]}
    return decode_request("chat_completions", payload)


def _modes(conv: Any, policy: CompilationPolicy | None = None, state: Any = None) -> dict[str, str]:
    plan = plan_compilation(
        conv, policy=policy or CompilationPolicy(enable_dedup=True), state=state
    )
    return {a.slot_id: a.mode for a in plan.actions}


def _two_reads(first_args: Any, second_args: Any, first: str = OUT, second: str = OUT) -> Any:
    return _conversation(
        _call("c1", "read", first_args),
        _result("c1", first),
        _call("c2", "read", second_args),
        _result("c2", second),
    )


# -- 1. Same file, same known arguments, no edit: eligible with positive savings --


def test_identical_read_is_duplicate_with_positive_savings() -> None:
    conv = _two_reads({"file_path": "a.py"}, {"file_path": "a.py"})
    plan = plan_compilation(conv, policy=CompilationPolicy(enable_dedup=True))
    duplicates = [a for a in plan.actions if a.mode == "duplicate"]
    assert [a.slot_id for a in duplicates] == ["msg:4"]
    assert duplicates[0].estimated_savings_tokens > 0


# -- 2. Path identity is exact: no pair may collapse ---------------------------


def test_exact_path_identity_pairs_are_distinct() -> None:
    pairs = [
        ("a.py", "b.py"),
        (".config.py", "config.py"),
        ("../a.py", "a.py"),
        ("/a.py", "a.py"),
        (" a.py", "a.py"),
        ("a.py ", "a.py"),
        ("./a.py", "a.py"),
        ("A.py", "a.py"),
    ]
    for first, second in pairs:
        conv = _two_reads({"file_path": first}, {"file_path": second})
        modes = _modes(conv)
        assert modes.get("msg:4") != "duplicate", (first, second)


# -- 3. Selectors are part of identity -----------------------------------------


def test_changed_selector_is_distinct() -> None:
    pairs = [
        ({"file_path": "a.py", "offset": 0}, {"file_path": "a.py", "offset": 100}),
        ({"file_path": "a.py", "limit": 10}, {"file_path": "a.py", "limit": 20}),
        ({"file_path": "a.py", "ref": "r1"}, {"file_path": "a.py", "ref": "r2"}),
        ({"file_path": "a.py", "offset": 0}, {"file_path": "a.py"}),
        (
            {"file_path": "a.py", "start_line": 1, "end_line": 5},
            {"file_path": "a.py", "start_line": 1, "end_line": 6},
        ),
    ]
    for first, second in pairs:
        conv = _two_reads(first, second)
        assert _modes(conv).get("msg:4") != "duplicate", (first, second)


def test_identical_selector_identity_is_duplicate() -> None:
    conv = _two_reads(
        {"file_path": "a.py", "offset": 10, "limit": 5},
        {"file_path": "a.py", "offset": 10, "limit": 5},
    )
    assert _modes(conv).get("msg:4") == "duplicate"


# -- 4. Incomplete identity: no identity-based reduction ----------------------


def test_incomplete_identity_never_falls_through_to_empty_key() -> None:
    cases = [
        ({}, {}),
        ({"target": "a.py"}, {"target": "a.py"}),
        ({"path": "a.py", "file_path": "b.py"}, {"path": "a.py", "file_path": "b.py"}),
        ({"file_path": ""}, {"file_path": ""}),
    ]
    for first, second in cases:
        conv = _two_reads(first, second)
        assert _modes(conv).get("msg:4") != "duplicate", (first, second)


def test_missing_origin_is_not_deduplicated() -> None:
    conv = _conversation(_result("ghost1", OUT), _result("ghost2", OUT))
    assert _modes(conv).get("msg:4") != "duplicate"


# -- 5. Intervening edits block deduplication ---------------------------------


def test_intervening_edit_blocks_duplicate_even_for_other_path() -> None:
    for edit_path in ("a.py", "other.py"):
        conv = _conversation(
            _call("c1", "read", {"file_path": "a.py"}),
            _result("c1", OUT),
            _call("e1", "edit", {"filePath": edit_path}),
            _result("e1", "edited"),
            _call("c2", "read", {"file_path": "a.py"}),
            _result("c2", OUT),
        )
        assert _modes(conv).get("msg:6") != "duplicate", edit_path


# -- 6. Same path, changed output, identical prefix ---------------------------


def test_changed_output_with_identical_prefix_is_not_duplicate() -> None:
    first = "x" * 600 + "A" * 100
    second = "x" * 600 + "B" * 100
    conv = _two_reads({"file_path": "a.py"}, {"file_path": "a.py"}, first, second)
    assert _modes(conv).get("msg:4") != "duplicate"


# -- 7. Threshold is measured in UTF-8 bytes ----------------------------------


def test_threshold_is_utf8_bytes() -> None:
    def modes(text: str) -> str | None:
        return _modes(_two_reads({"file_path": "a.py"}, {"file_path": "a.py"}, text, text)).get(
            "msg:4"
        )

    assert len(("y" * 511).encode()) == 511
    assert modes("y" * 511) != "duplicate"
    assert len(("y" * 512).encode()) == 512
    assert modes("y" * 512) == "duplicate"
    # Multibyte: 256 x "é" is exactly 512 UTF-8 bytes; 255 x "é" + "x" is 511.
    assert len(("é" * 256).encode()) == 512
    assert modes("é" * 256) == "duplicate"
    assert modes("é" * 255 + "x") != "duplicate"


# -- 2d. Selectors are decoded identically across all three protocols --------


def test_selectors_decoded_across_protocols() -> None:
    chat = _conversation(
        _call("c1", "read", {"file_path": "a.py", "offset": 0, "limit": 5}),
        _result("c1", OUT),
    )
    responses = decode_request(
        "responses",
        {
            "model": "m",
            "input": [
                {
                    "type": "function_call",
                    "call_id": "c1",
                    "name": "read",
                    "arguments": '{"file_path": "a.py", "offset": 0, "limit": 5}',
                },
                {"type": "function_call_output", "call_id": "c1", "output": OUT},
            ],
        },
    )
    anthropic = decode_request(
        "anthropic_messages",
        {
            "model": "m",
            "messages": [
                {"role": "user", "content": "read a.py"},
                {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": "c1",
                            "name": "read",
                            "input": {"file_path": "a.py", "offset": 0, "limit": 5},
                        }
                    ],
                },
                {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": "c1",
                            "content": [{"type": "text", "text": OUT}],
                        }
                    ],
                },
            ],
        },
    )
    expected = (("limit", "5"), ("offset", "0"))
    for conv in (chat, responses, anthropic):
        call = conv.tool_calls[0]
        assert call.file_path == "a.py"
        assert call.identity_selectors == expected
        assert call.identity_complete is True


# -- 3b. Byte equality is verified after hashing ------------------------------
def test_hash_collision_does_not_equate_different_text(monkeypatch: Any) -> None:
    class _ConstantDigest:
        def __init__(self, data: bytes = b"") -> None:
            self._data = data

        def update(self, data: bytes) -> None:
            self._data += data

        def hexdigest(self) -> str:
            return "0" * 64

    monkeypatch.setattr(
        "terse.core.interception.hashlib.sha256", lambda data=b"": _ConstantDigest(data)
    )
    conv = _two_reads(
        {"file_path": "a.py"},
        {"file_path": "a.py"},
        "x" * 700,
        "y" * 700,
    )
    assert _modes(conv).get("msg:4") != "duplicate"


# -- 5b. Duplicate stubs anchor to originals, never to other stubs ------------


def test_third_identical_read_anchors_to_first_original() -> None:
    conv = _conversation(
        _call("c1", "read", {"file_path": "a.py"}),
        _result("c1", OUT),
        _call("c2", "read", {"file_path": "a.py"}),
        _result("c2", OUT),
        _call("c3", "read", {"file_path": "a.py"}),
        _result("c3", OUT),
    )
    plan = plan_compilation(conv, policy=CompilationPolicy(enable_dedup=True))
    by_slot = {a.slot_id: a for a in plan.actions if a.mode == "duplicate"}
    assert set(by_slot) == {"msg:4", "msg:6"}
    assert by_slot["msg:4"].duplicate_of == "msg:2"
    assert by_slot["msg:6"].duplicate_of == "msg:2"


# -- 5c. A committed (already stubbed) slot is not a duplicate anchor ---------


def test_committed_stub_is_not_a_duplicate_anchor() -> None:
    conv = _conversation(
        _call("c1", "read", {"file_path": "a.py"}),
        _result("c1", OUT),
        _call("c2", "read", {"file_path": "a.py"}),
        _result("c2", OUT),
    )
    stub = "[terse] earlier stub\n" + "z" * 200
    state = SessionCompactionState(
        committed_slots=(("msg:2", hashlib.sha256(OUT.encode()).hexdigest()[:16], stub),)
    )
    plan = plan_compilation(conv, policy=CompilationPolicy(enable_dedup=True), state=state)
    duplicates = [a for a in plan.actions if a.mode == "duplicate"]
    assert duplicates == []


def test_committed_stub_cannot_supersede_visible_read() -> None:
    # msg:4 is already a stub in the model's context: it must not be the reason
    # msg:2 (still fully visible) is stubbed too.
    conv = _two_reads({"file_path": "a.py"}, {"file_path": "a.py"})
    stub = "terse-filtered: earlier stub\n" + "z" * 200
    state = SessionCompactionState(
        committed_slots=(("msg:4", hashlib.sha256(OUT.encode()).hexdigest(), stub),)
    )
    plan = plan_compilation(
        conv,
        policy=CompilationPolicy(epoch_watermark_tokens=0),
        state=state,
    )
    by_slot = {a.slot_id: a.mode for a in plan.actions}
    assert by_slot.get("msg:2") != "supersession"


# -- 2b. Grounding hash is a whole-file hash: never applied to partial reads --


def test_grounding_dedup_requires_full_read() -> None:
    body = "def f():\n    return 1\n" * 40
    grounded = hashlib.sha256(body.strip().encode()).hexdigest()
    policy = CompilationPolicy(enable_grounding_dedup=True)
    state = SessionCompactionState(grounded_files=(("a.py", grounded),))

    def modes_for(args: dict[str, Any]) -> dict[str, str]:
        conv = _conversation(_call("c1", "read", args), _result("c1", body))
        return _modes(conv, policy, state)

    assert modes_for({"file_path": "a.py"}).get("msg:2") == "grounding_dup"
    assert modes_for({"file_path": "a.py", "offset": 10}).get("msg:2") != "grounding_dup"


# -- 2c. Supersession needs slice coverage, not just the same path ------------


def test_partial_read_cannot_supersede_disjoint_slice() -> None:
    conv = _conversation(
        _call("c1", "read", {"file_path": "a.py", "offset": 0, "limit": 10}),
        _result("c1", OUT),
        _call("c2", "read", {"file_path": "a.py", "offset": 100, "limit": 10}),
        _result("c2", "y" * 700),
    )
    plan = plan_compilation(
        conv, policy=CompilationPolicy(enable_supersession=True, epoch_watermark_tokens=1)
    )
    superseded = [a for a in plan.actions if a.mode == "supersession"]
    assert superseded == []


def test_full_read_supersedes_earlier_partial_read() -> None:
    conv = _conversation(
        _call("c1", "read", {"file_path": "a.py", "offset": 0, "limit": 10}),
        _result("c1", OUT),
        _call("c2", "read", {"file_path": "a.py"}),
        _result("c2", "y" * 700),
    )
    plan = plan_compilation(
        conv, policy=CompilationPolicy(enable_supersession=True, epoch_watermark_tokens=1)
    )
    superseded = [a.slot_id for a in plan.actions if a.mode == "supersession"]
    assert "msg:2" in superseded


# -- 9. Scope: same relative name under distinct roots stays distinct --------


def test_same_relative_name_under_distinct_roots_is_distinct() -> None:
    conv = _two_reads({"file_path": "/root1/a.py"}, {"file_path": "/root2/a.py"})
    assert _modes(conv).get("msg:4") != "duplicate"


# -- 8. A -> A -> A with epoch compaction and a failed blob retention --------


def test_duplicate_is_not_anchored_to_superseded_slot() -> None:
    conv = _conversation(
        _call("c1", "read", {"file_path": "a.py"}),
        _result("c1", OUT),
        _call("c2", "read", {"file_path": "a.py"}),
        _result("c2", OUT),
        _call("c3", "read", {"file_path": "a.py"}),
        _result("c3", "y" * 700),
    )
    plan = plan_compilation(
        conv,
        policy=CompilationPolicy(enable_supersession=True, epoch_watermark_tokens=1),
    )
    modes = {a.slot_id: a.mode for a in plan.actions}
    assert modes.get("msg:2") == "supersession"
    assert modes.get("msg:4") != "duplicate"


def _run(coro: Any) -> Any:
    import asyncio

    return asyncio.run(coro)


def _interceptor(tmp_path: Any) -> tuple[Any, list[dict[str, Any]]]:
    import httpx2

    from terse.interceptor import InterceptorConfig, RequestInterceptor

    captured: list[dict[str, Any]] = []

    def handler(req: httpx2.Request) -> httpx2.Response:
        captured.append(json.loads(req.content.decode("utf-8")))
        return httpx2.Response(
            200,
            json={
                "id": "resp-1",
                "object": "chat.completion",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 10, "completion_tokens": 1, "total_tokens": 11},
            },
        )

    config = InterceptorConfig(
        upstream_url="https://upstream.test/v1/chat/completions",
        workspace=tmp_path,
        optimize=True,
        active_context=True,
        recovery_surface="mcp",
        record_path=tmp_path / "records.jsonl",
        record_decisions=True,
    )
    app = RequestInterceptor(config, transport=httpx2.MockTransport(handler)).app()
    return app, captured


def _three_reads_payload() -> dict[str, Any]:
    messages: list[dict[str, Any]] = [{"role": "user", "content": "read a.py three times"}]
    for i in range(3):
        cid = f"c{i}"
        messages.append(_call(cid, "read", {"file_path": "a.py"}))
        messages.append(_result(cid, OUT))
    return {"model": "m", "messages": messages}


def test_duplicate_stub_recovers_exact_original(tmp_path: Any) -> None:
    import re

    import httpx2

    from terse.application import TerseService

    app, captured = _interceptor(tmp_path)

    async def send() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=_three_reads_payload())
            assert response.status_code == 200

    _run(send())
    messages = captured[0]["messages"]
    assert messages[2]["content"] == OUT
    stubs = [messages[4]["content"], messages[6]["content"]]
    assert all("[duplicate output unchanged from earlier turn]" in s for s in stubs)
    service = TerseService(tmp_path)
    for stub in stubs:
        ref = re.search(r"blob:[0-9a-f]{64}", stub)
        assert ref is not None
        recovered = service.recover(ref.group(0))
        assert recovered.status == "ok"
        assert recovered.data == OUT.encode("utf-8")


def test_failed_blob_retention_keeps_original(tmp_path: Any, monkeypatch: Any) -> None:
    import re

    import httpx2

    from terse.application import TerseService

    app, captured = _interceptor(tmp_path)
    real = TerseService.retain_tool_snapshot
    state = {"failed": False}

    def flaky(self: Any, content: str, **kwargs: Any) -> Any:
        if not state["failed"]:
            state["failed"] = True
            raise RuntimeError("disk full")
        return real(self, content, **kwargs)

    monkeypatch.setattr(TerseService, "retain_tool_snapshot", flaky)

    async def send() -> None:
        transport = httpx2.ASGITransport(app=app)
        async with httpx2.AsyncClient(transport=transport, base_url="http://test") as client:
            response = await client.post("/v1/chat/completions", json=_three_reads_payload())
            assert response.status_code == 200

    _run(send())
    messages = captured[0]["messages"]
    # First duplicate retention failed: the native result is untouched.
    assert messages[4]["content"] == OUT
    # The next duplicate still works and stays exactly recoverable.
    stub = messages[6]["content"]
    assert "[duplicate output unchanged from earlier turn]" in stub
    ref = re.search(r"blob:[0-9a-f]{64}", stub)
    assert ref is not None
    recovered = TerseService(tmp_path).recover(ref.group(0))
    assert recovered.status == "ok"
    assert recovered.data == OUT.encode("utf-8")
