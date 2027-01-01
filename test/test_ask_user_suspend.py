"""AskUserTool 新流程（原地挂起）单元测试。"""

from __future__ import annotations

import threading
import time

from core.pending import PendingHub
from core.pending.lookup import live_pending, register_hub, unregister_hub
from core.pending.formatting import format_question_answers, map_choice_text
from core.tools.ask_user import AskUserTool
from core.tools.call_context import (
    ToolCallContext,
    reset_current_tool_call,
    set_current_tool_call,
)
from core.tools.result import ToolResult


QUESTIONS = [
    {
        "question": "你喜欢的颜色？",
        "header": "颜色",
        "options": [
            {"label": "红色", "description": "热情"},
            {"label": "蓝色", "description": "冷静"},
        ],
        "multi_select": False,
    }
]


def _wait_for(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def _make_ctx(hub, tool_use_id="tu1", call_index=0):
    ctx = ToolCallContext(
        session_key=hub.session_key,
        turn_id="turn1",
        call_index=call_index,
        tool_use_id=tool_use_id,
        tool_name="ask_user",
        interface="web",
        pending_hub=hub,
    )
    return ctx


def test_ask_user_without_ctx_returns_error():
    tool = AskUserTool(cwd=".")
    result = tool.execute(questions=QUESTIONS)
    assert isinstance(result, ToolResult)
    assert result.error is True
    assert result.conclusion is None
    assert "待答上下文" in result.output


def test_ask_user_suspends_and_returns_answer_after_resolution():
    hub = PendingHub("ws:sess")
    tool = AskUserTool(cwd=".")
    ctx = _make_ctx(hub)
    out = {}

    def _run():
        token = set_current_tool_call(ctx)
        try:
            out["result"] = tool.execute(questions=QUESTIONS)
        finally:
            reset_current_tool_call(token)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_for(hub.has_pending)
    rid = hub.head_request_id()
    snap = hub.snapshot()
    assert snap["total"] == 1
    assert snap["pending"][0]["kind"] == "question"
    assert snap["pending"][0]["questions"][0]["question"] == "你喜欢的颜色？"

    from core.turn.pending_dispatch import resolve_request_via_hub
    resolved = resolve_request_via_hub(
        hub, rid, answers=[{"id": 0, "selected": ["蓝色"], "custom": ""}],
    )
    assert resolved.outcome == "answered"
    th.join(timeout=3)
    assert not th.is_alive()
    result = out["result"]
    assert not result.error
    assert result.conclusion is None
    assert "蓝色" in result.output
    assert "你喜欢的颜色？" in result.output
    assert result.meta.get("outcome") == "answered"
    assert hub.has_pending() is False


def test_ask_user_free_text_and_cancellation():
    hub = PendingHub("ws:sess2")
    tool = AskUserTool(cwd=".")
    out = {}

    def _run():
        token = set_current_tool_call(_make_ctx(hub, "tu2"))
        try:
            out["result"] = tool.execute(questions=QUESTIONS)
        finally:
            reset_current_tool_call(token)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    assert _wait_for(hub.has_pending)
    hub.cancel_all(outcome="cancelled", source="cancel")
    th.join(timeout=3)
    assert not th.is_alive()
    result = out["result"]
    assert result.error
    assert result.meta.get("outcome") == "cancelled"


def test_formatting_pure_helpers():
    text = format_question_answers(
        QUESTIONS, answers=[{"id": 0, "selected": ["红色"], "custom": ""}]
    )
    assert text == "你喜欢的颜色？ 红色"
    text2 = format_question_answers(QUESTIONS, text="紫色")
    assert text2 == "你喜欢的颜色？ 紫色"
    assert map_choice_text(QUESTIONS, "2") == "蓝色"
    assert map_choice_text(QUESTIONS, "3") == "3"
    assert map_choice_text(QUESTIONS * 2, "1") == "1"


def test_live_pending_lookup_by_registered_hub():
    class _R:
        pending_hub = None
        pending_session_key = "ws:lookup"

    hub = PendingHub("ws:lookup")
    register_hub("ws:lookup", hub)
    try:
        runner = _R()
        assert live_pending(runner) is None
        from core.pending import KIND_QUESTION, PendingInteraction
        hub.register(PendingInteraction(
            request_id="q1", session_key="ws:lookup", turn_id="t",
            tool_use_id="tu", tool_name="ask_user", call_index=0,
            kind=KIND_QUESTION, card={"questions": QUESTIONS},
        ))
        assert live_pending(runner) is hub
    finally:
        unregister_hub("ws:lookup", hub)
    assert live_pending(_R()) is None


def test_ask_user_returns_cancelled_when_context_already_cancelled():
    hub = PendingHub("ws:cancel-early")
    tool = AskUserTool(cwd=".")
    ctx = _make_ctx(hub, "tu-cancel")
    ctx._is_cancelled = lambda: True
    token = set_current_tool_call(ctx)
    try:
        result = tool.execute(questions=QUESTIONS)
    finally:
        reset_current_tool_call(token)
    assert result.error
    assert result.meta.get("outcome") == "cancelled"
    assert not hub.has_pending()


def test_ask_user_cancels_self_when_cancel_all_races_registration():
    hub = PendingHub("ws:cancel-race")
    tool = AskUserTool(cwd=".")
    ctx = _make_ctx(hub, "tu-race")
    orig_register = hub.register

    def _cancel_then_register(item, handler=None):
        # 模拟取消发生在登记前：epoch 变化必须让工具自行结算而不是永久等待
        hub.cancel_all(outcome="cancelled", source="cancel")
        return orig_register(item, handler)

    hub.register = _cancel_then_register
    out = {}

    def _run():
        token = set_current_tool_call(ctx)
        try:
            out["result"] = tool.execute(questions=QUESTIONS)
        finally:
            reset_current_tool_call(token)

    th = threading.Thread(target=_run, daemon=True)
    th.start()
    th.join(timeout=3)
    assert not th.is_alive()
    assert out["result"].error
    assert out["result"].meta.get("outcome") == "cancelled"
    assert not hub.has_pending()


def test_ask_user_rejects_interface_without_pending_channel():
    import importlib

    importlib.import_module("core.interfaces.email.profile")
    hub = PendingHub("ws:email")
    tool = AskUserTool(cwd=".")
    ctx = _make_ctx(hub, "tu-email")
    ctx.interface = "email"
    token = set_current_tool_call(ctx)
    try:
        result = tool.execute(questions=QUESTIONS)
    finally:
        reset_current_tool_call(token)
    assert result.error is True
    assert "无待答通道" in result.output
    assert not hub.has_pending()
