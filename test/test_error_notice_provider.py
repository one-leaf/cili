"""error_notice 提供者：循环异常退出（turn/end status=error）落盘 UI 错误提示。

只写 interactive 会话、只在 status=error 时触发；消息带 created_at（前端显示
时间），且 error_notice 不进 LLM 上下文；execute_turn 兜底落盘与钩子幂等去重。
"""

from __future__ import annotations

import re
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.kernel import HookBus
from core.runtime.providers import error_notice


def _notices(session):
    return [
        m for m in session.messages
        if (m.get("_meta") or {}).get("error_notice")
    ]


def test_registers_turn_end():
    bus = HookBus()
    error_notice.register(bus)
    bus.freeze()
    assert bus.has("turn/end")


def test_non_error_status_writes_nothing(runner):
    bus = HookBus()
    error_notice.register(bus)
    bus.freeze()
    bus.emit("turn/end", state=runner, status="completed", summary="ok",
             outcome="completed")
    assert _notices(runner.session) == []


def test_autonomous_session_is_skipped():
    called = []
    state = SimpleNamespace(
        _mode="autonomous",
        session=SimpleNamespace(
            messages=[],
            add_message=lambda *a, **k: called.append((a, k)),
            save=lambda: called.append("save"),
        ),
    )
    error_notice.notify(state, "boom")
    assert called == []


def test_new_turn_error_persists_notice_with_reason_and_time(runner):
    with patch.object(runner.turn_context, "call_llm",
                      side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            runner.run("hi")
    notices = _notices(runner.session)
    assert len(notices) == 1
    msg = notices[0]
    assert msg["role"] == "assistant"
    assert msg["content"] == "错误: boom"
    created_at = msg["_meta"].get("created_at", "")
    assert re.match(r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}$", created_at), created_at


def test_resume_error_persists_notice(runner):
    """恢复路径（看门狗/后台通知）不经 execute_turn，也要落盘错误提示。"""
    with patch.object(runner.turn_context, "call_llm",
                      side_effect=RuntimeError("HTTP 500")):
        with pytest.raises(RuntimeError):
            runner.resume_after_ask_user()
    notices = _notices(runner.session)
    assert len(notices) == 1
    assert notices[0]["content"] == "错误: HTTP 500"


def test_turn_end_summary_carries_error_reason(runner):
    bus = HookBus()
    seen = []
    bus.on("turn/end", lambda **kw: seen.append(kw))
    bus.freeze()
    runner._hook_bus = bus
    with patch.object(runner.turn_context, "call_llm",
                      side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            runner.run("hi")
    assert seen and seen[0]["status"] == "error"
    assert seen[0]["summary"] == "boom"


def test_persist_turn_error_is_idempotent(runner):
    """钩子先落盘后 execute_turn 兜底再写一次，不得产出重复气泡。"""
    from core.turn.turn_dispatch import persist_turn_error

    persist_turn_error(runner, "boom")
    persist_turn_error(runner, "boom")
    assert len(_notices(runner.session)) == 1


def test_persist_turn_error_allows_trailing_file_card(runner):
    """turn_complete 的交付卡片夹在错误提示后，去重仍能识别。"""
    from core.turn.turn_dispatch import persist_turn_error

    persist_turn_error(runner, "boom")
    runner.session.add_message("assistant", "📎 [f](path)",
                               meta={"file_card": {"path": "path"}})
    persist_turn_error(runner, "boom")
    assert len(_notices(runner.session)) == 1


def test_repeated_same_error_across_turns_not_suppressed(runner):
    """跨回合出现同名报错（中间隔着用户消息）应各自落盘。"""
    for text in ("hi", "hi again"):
        with patch.object(runner.turn_context, "call_llm",
                          side_effect=RuntimeError("boom")):
            with pytest.raises(RuntimeError):
                runner.run(text)
    assert len(_notices(runner.session)) == 2


def test_notice_visible_in_ui_history_with_created_at(runner):
    """前端重拉历史（turn_complete 后）拿到的消息带 created_at。"""
    from core.session.session import load_history_messages

    with patch.object(runner.turn_context, "call_llm",
                      side_effect=RuntimeError("boom")):
        with pytest.raises(RuntimeError):
            runner.run("hi")
    history = load_history_messages(runner.session.session_dir)
    notices = [m for m in history if (m.get("_meta") or {}).get("error_notice")]
    assert notices and notices[0]["content"] == "错误: boom"
    assert notices[0]["_meta"].get("created_at")