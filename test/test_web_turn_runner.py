"""web.turn_runner：ack 后后台回合的所有权、事件与收尾。"""

from __future__ import annotations

import asyncio
import queue
from types import SimpleNamespace

import pytest

from core.event_bus import get_event_bus
from core.output_sink import OutputSink
from core.turn.turn_queue import QueuedTurn, turn_queue
from web import turn_runner
from web.deps import _bind_default_sink


def _runner(workspace_uuid="ws-turn", session_id="sess-turn"):
    runner = SimpleNamespace(
        workspace_uuid=workspace_uuid,
        current_session_id=session_id,
        current_turn_id="turn-1",
        default_sink=None,
        sink=None,
        session=SimpleNamespace(messages=[]),
    )
    _bind_default_sink(runner, workspace_uuid, session_id)
    return runner


def _drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def test_background_turn_publishes_text_and_turn_complete(monkeypatch):
    runner = _runner()
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-turn", "sess-turn")

    def fake_execute(prepared, sink, **kwargs):
        sink.on_text("hello")
        sink.on_turn_complete()

    monkeypatch.setattr(turn_runner, "execute_turn", fake_execute)
    try:
        async def run():
            task = turn_runner.start_turn(
                runner, SimpleNamespace(runner=runner), "ws-turn:sess-turn")
            await task

        asyncio.run(run())
        events = _drain(q)
    finally:
        bus.unsubscribe(q)

    assert any(e["type"] == "text" and e["content"] == "hello" for e in events)
    assert any(e["type"] == "turn_complete" for e in events)
    assert runner._turn_complete_seq == 1


def test_aborted_turn_gets_turn_complete_fallback(monkeypatch):
    """execute_turn 的 aborted 早返回不经过 runner.run，后台任务要补收尾。"""
    runner = _runner()
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-turn", "sess-turn")

    monkeypatch.setattr(turn_runner, "execute_turn", lambda prepared, sink, **kw: None)
    try:
        async def run():
            task = turn_runner.start_turn(
                runner, SimpleNamespace(runner=runner), "ws-turn:sess-turn")
            await task

        asyncio.run(run())
        events = _drain(q)
    finally:
        bus.unsubscribe(q)

    assert any(e["type"] == "turn_complete" for e in events)
    assert runner._turn_complete_seq == 1


def test_error_publishes_error_and_turn_complete(monkeypatch):
    runner = _runner()
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-turn", "sess-turn")

    def fake_execute(prepared, sink, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(turn_runner, "execute_turn", fake_execute)
    try:
        async def run():
            task = turn_runner.start_turn(
                runner, SimpleNamespace(runner=runner), "ws-turn:sess-turn")
            with pytest.raises(RuntimeError):
                await task

        asyncio.run(run())
        events = _drain(q)
    finally:
        bus.unsubscribe(q)

    assert any(e["type"] == "error" and "boom" in e["content"] for e in events)
    assert any(e["type"] == "turn_complete" for e in events)


def test_stale_panel_turn_is_blocked_before_execute(monkeypatch):
    """面板会话绑定的工作流不存在时不进入 LLM 回合，只发错误并收尾。"""
    key = "ws-stale:sess-stale"
    runner = _runner(workspace_uuid="ws-stale", session_id="sess-stale")
    runner.session.metadata = {"workflow_panel": {"workflow_id": "deadbeef"}}
    executed, released = [], []
    monkeypatch.setattr(turn_runner, "execute_turn",
                        lambda *a, **k: executed.append(1))
    monkeypatch.setattr(turn_runner, "_release_session_run", released.append)
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-stale", "sess-stale")
    try:
        async def run():
            task = turn_runner.start_turn(
                runner, SimpleNamespace(runner=runner), key)
            await task
        asyncio.run(run())
        events = _drain(q)
    finally:
        bus.unsubscribe(q)

    assert executed == []
    assert any(e["type"] == "error"
               and "请点击新建工作流" in e["content"] for e in events)
    assert any(e["type"] == "turn_complete" for e in events)
    assert released == [key]


def test_pump_runs_queued_batch_and_releases_claim(monkeypatch):
    """泵队列：取批、执行、释放认领，并把投递事件发给 default_sink。"""
    key = "ws-pump:sess-pump"
    runner = SimpleNamespace(
        workspace_uuid="ws-pump",
        current_session_id="sess-pump",
        default_sink=OutputSink(),
        session=SimpleNamespace(messages=[]),
    )
    executed, released = [], []
    monkeypatch.setattr(turn_runner, "registry", SimpleNamespace(get=lambda k: runner))
    monkeypatch.setattr(turn_runner, "_claim_session_run", lambda k: True)
    monkeypatch.setattr(turn_runner, "_release_session_run", released.append)
    monkeypatch.setattr(
        turn_runner, "execute_turn",
        lambda prepared, sink, **kw: executed.append(prepared.user_input),
    )
    turn_queue.enqueue(key, QueuedTurn(
        item_id="", content="排队的消息", user_input="排队的消息", interface="web"))
    try:
        turn_runner._pump_queue(key)
    finally:
        turn_queue.clear(key)

    assert executed == ["排队的消息"]
    assert released == [key]
    assert not turn_queue.has_items(key)


def test_ask_user_close_event_goes_to_bus(monkeypatch):
    runner = _runner()
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-turn", "sess-turn")

    def fake_execute(prepared, sink, on_ask_user_answered=None, **kwargs):
        on_ask_user_answered("call_1", "answer")

    monkeypatch.setattr(turn_runner, "execute_turn", fake_execute)
    try:
        async def run():
            task = turn_runner.start_turn(
                runner, SimpleNamespace(runner=runner), "ws-turn:sess-turn")
            await task

        asyncio.run(run())
        events = _drain(q)
    finally:
        bus.unsubscribe(q)

    close = [e for e in events
             if e["type"] == "tool_result" and e.get("tool") == "ask_user"]
    assert close and close[0]["tool_use_id"] == "call_1"