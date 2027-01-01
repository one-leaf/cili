"""IM 待答串行卡片：队首文本渲染、编号审批回映射、无通道接口 fail-closed。"""

from __future__ import annotations

import asyncio
import threading
from types import SimpleNamespace

from core.approval.approval_labels import (
    ABORT_LABEL,
    APPROVE_LABEL,
    REJECT_LABEL,
    REMEMBER_LABEL,
)
from core.pending import KIND_APPROVAL, PendingHub, PendingInteraction
from core.pending.formatting import format_pending_card


def _approval_questions():
    return [{
        "question": "运行命令：echo hi",
        "header": "权限确认",
        "options": [
            {"label": APPROVE_LABEL, "description": "批准"},
            {"label": REMEMBER_LABEL, "description": "一直允许"},
            {"label": REJECT_LABEL, "description": "拒绝"},
            {"label": ABORT_LABEL, "description": "终止"},
        ],
        "intent": {"kind": "approval"},
    }]


def _approval_item(rid="a1"):
    return PendingInteraction(
        request_id=rid,
        session_key="ws:s1",
        turn_id="t1",
        tool_use_id="tu1",
        tool_name="bash",
        call_index=0,
        kind=KIND_APPROVAL,
        interface="qq",
        card={"questions": _approval_questions()},
        payload={"decision_id": "d1", "tool": "bash", "kind": "command"},
    )


def test_format_pending_card_shows_header_options_and_queue_position():
    card = {
        "kind": "approval",
        "request_id": "a1",
        "questions": _approval_questions(),
    }
    text = format_pending_card(card, index=1, total=3)
    assert "权限确认（1 / 3）" in text
    assert "运行命令：echo hi" in text
    assert f"1. {APPROVE_LABEL}" in text
    assert f"4. {ABORT_LABEL}" in text
    assert format_pending_card({"kind": "question", "questions": []}) == ""


def test_im_approval_answer_maps_number_to_decision():
    from core.interfaces.common.ask_user import try_resolve_live_pending

    cases = [
        ("1", APPROVE_LABEL, "approved", "approve"),
        ("2", REMEMBER_LABEL, "remembered", "remember"),
        ("3", REJECT_LABEL, "denied", "deny"),
        ("4", ABORT_LABEL, "aborted", "abort"),
    ]
    for numeric, _label, expected_outcome, expected_decision in cases:
        hub = PendingHub("ws:s1")
        hub.register(_approval_item())
        out = {}
        th = threading.Thread(
            target=lambda: out.setdefault("res", hub.wait("a1", timeout=3)),
            daemon=True,
        )
        th.start()
        runner = SimpleNamespace(pending_hub=hub, pending_session_key="ws:s1")
        assert try_resolve_live_pending(runner, numeric) is True
        th.join(timeout=3)
        assert not th.is_alive()
        res = out["res"]
        assert res.outcome == expected_outcome
        assert res.decision == expected_decision
        assert hub.has_pending() is False


def test_im_approval_non_answer_text_keeps_card():
    from core.interfaces.common.ask_user import try_resolve_live_pending

    hub = PendingHub("ws:s1")
    hub.register(_approval_item())
    runner = SimpleNamespace(pending_hub=hub, pending_session_key="ws:s1")
    assert try_resolve_live_pending(runner, "先看看再说") is False
    assert hub.has_request("a1")


def test_qq_sink_renders_pending_head_once_per_head():
    from core.interfaces.qq.sink import QQSink

    rt = SimpleNamespace(
        cfg=SimpleNamespace(
            flush_interval_seconds=0.0, flush_max_wait_seconds=0.0,
            msg_format="text",
        ),
        limiter=None, api=SimpleNamespace(next_msg_seq=lambda: 7),
        loop=None, state=None, account_id="acc",
    )
    sink = QQSink(rt, "openid", "msgid")
    pushed: list[tuple[str, bool]] = []

    class _T:
        sent_ok = 0
        failed = False

        def push(self, text, *, final):
            pushed.append((text, final))

        def restart(self):
            pass

        def close(self):
            pass

    from core.interfaces.qq.stream_controller import StreamingController

    sink._target = _T()
    sink._controller = StreamingController(sink._target, flush_interval=0.0, max_wait=0.0)
    snap = {
        "pending": [{
            "kind": "approval", "request_id": "a1", "tool_use_id": "tu1",
            "questions": _approval_questions(),
        }],
        "head_request_id": "a1", "total": 2,
    }
    sink.on_pending_update(snap)
    assert len(pushed) == 1
    assert "权限确认（1 / 2）" in pushed[-1][0]
    sink.on_pending_update(snap)
    assert len(pushed) == 1  # 同一队首不重复下发
    snap2 = {
        "pending": [{
            "kind": "question", "request_id": "q2", "tool_use_id": "tu2",
            "questions": [{"question": "继续吗？", "header": "确认",
                           "options": [{"label": "是", "description": ""}]}],
        }],
        "head_request_id": "q2", "total": 1,
    }
    sink.on_pending_update(snap2)
    assert len(pushed) == 2
    assert "继续吗？" in pushed[-1][0]


def test_wechat_sink_renders_pending_head_immediately():
    from core.interfaces.wechat.sink import WechatSink

    rt = SimpleNamespace(cfg=SimpleNamespace(), loop=None, outbound=None, typing=None)
    sink = WechatSink(rt, "u1")
    sent: list[str] = []

    async def fake_flush(raw: str) -> None:
        sent.append(raw)

    sink._flush = fake_flush
    sink._submit = lambda coro: asyncio.run(coro)
    snap = {
        "pending": [{
            "kind": "approval", "request_id": "a1", "tool_use_id": "tu1",
            "questions": _approval_questions(),
        }],
        "head_request_id": "a1", "total": 1,
    }
    sink.on_pending_update(snap)
    assert len(sent) == 1
    assert "运行命令：echo hi" in sent[0]
    assert sink._buffer == ""


def test_permission_runtime_no_channel_interface_fails_closed(tmp_path):
    import core.interfaces.email.profile  # noqa: F401 —— 注册 email 档案
    from core.approval.approval_runtime import PermissionRuntime
    from core.security.permission_state import PermissionStore
    from core.tools.call_context import ToolCallContext

    hub = PendingHub("ws:s1")
    ctx = ToolCallContext(
        session_key="ws:s1", turn_id="t1", call_index=0,
        tool_use_id="tu1", tool_name="bash", interface="email",
        pending_hub=hub,
    )
    runtime = PermissionRuntime(
        store=PermissionStore(), session_dir=tmp_path,
        session_key="ws:s1", interface="email",
    )
    res = runtime.authorize_after_gate({
        "decision_id": "d1", "tool": "bash", "kind": "command",
        "command": "echo hi", "verdict": "ask", "summary": "询问",
    }, ctx)
    assert res is not None and res.error
    assert "无询问通道" in res.output
    assert hub.has_pending() is False
