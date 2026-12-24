"""服务端实时状态定时推送（web.state_push）：变化才广播、上下文节流与收尾补发。"""

import asyncio
import copy
import queue
from types import SimpleNamespace

from core.event_bus import EventBus
from web import state_push


def _drain(q):
    events = []
    while True:
        try:
            events.append(q.get_nowait())
        except queue.Empty:
            return events


def _setup(monkeypatch, ws, activity, status, context):
    """注入独立的 EventBus 与快照函数；返回 (broadcaster, bus, queue)。"""
    bus = EventBus()
    q = queue.Queue()
    bus.subscribe(q, ws)
    monkeypatch.setattr(state_push, "get_event_bus", lambda: bus)
    monkeypatch.setattr(
        state_push, "session_control",
        SimpleNamespace(activity_map=lambda w: copy.deepcopy(activity)),
    )
    monkeypatch.setattr(state_push, "build_session_status_payload", status)
    monkeypatch.setattr(state_push, "build_session_context_payload", context)
    b = state_push.StateBroadcaster(tick_seconds=0.01, context_min_interval=60.0)
    return b, bus, q


def test_pushes_snapshots_only_on_change(monkeypatch):
    ws, sid = "ws-push", "s1"
    running = {"value": True}
    tokens = {"value": 100}

    activity = {sid: {"running": True, "background": 0}}

    def status(w, s):
        return {
            "running": running["value"],
            "busy": running["value"],
            "background": {"agents": 0, "shells": 0, "active": 0, "items": []},
            "queue_length": 0,
            "queue_items": [],
            "queue_paused": False,
            "queue_reason": "",
        }

    def context(w, s):
        return {"session_id": s, "context_tokens": tokens["value"]}

    b, bus, q = _setup(monkeypatch, ws, activity, status, context)

    asyncio.run(b.tick())
    events = _drain(q)
    assert [e["type"] for e in events] == [
        "session_activity", "session_status", "session_context",
    ]
    assert events[0]["activity"] == activity
    assert events[1]["running"] is True and events[1]["session_id"] == sid
    assert events[2]["context"]["context_tokens"] == 100

    # 未变化：不再广播，也不重算上下文
    asyncio.run(b.tick())
    assert _drain(q) == []

    # 上下文变化但仍在节流窗口内，不重算；放宽间隔后推送新值
    tokens["value"] = 200
    asyncio.run(b.tick())
    assert _drain(q) == []
    b.context_min_interval = 0.0
    asyncio.run(b.tick())
    events = _drain(q)
    assert [e["type"] for e in events] == ["session_context"]
    assert events[0]["context"]["context_tokens"] == 200

    # 回合结束：活动清空 + 状态转空闲 + 补发最终上下文快照
    activity.clear()
    running["value"] = False
    tokens["value"] = 250
    asyncio.run(b.tick())
    events = _drain(q)
    types = [e["type"] for e in events]
    assert "session_activity" in types and "session_status" in types
    assert types.count("session_context") == 1
    assert next(e for e in events if e["type"] == "session_activity")["activity"] == {}
    assert next(e for e in events if e["type"] == "session_status")["running"] is False
    assert next(e for e in events if e["type"] == "session_context")[
        "context"]["context_tokens"] == 250

    # 收尾后移出跟踪：下一拍无变化
    asyncio.run(b.tick())
    assert _drain(q) == []

    bus.unsubscribe(q)


def test_no_subscribers_skips_computation(monkeypatch):
    bus = EventBus()
    monkeypatch.setattr(state_push, "get_event_bus", lambda: bus)
    monkeypatch.setattr(
        state_push, "session_control",
        SimpleNamespace(activity_map=lambda w: (_ for _ in ()).throw(
            AssertionError("无订阅者不应计算快照"))),
    )
    b = state_push.StateBroadcaster(tick_seconds=0.01)
    asyncio.run(b.tick())
