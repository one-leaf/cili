"""会话变更事件：普通会话创建/重命名/删除的广播形状。"""

import queue

from core.event_bus import get_event_bus
from core.session.session_events import publish_session_changed


def test_publish_session_changed_shape():
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-1")
    try:
        publish_session_changed("ws-1", "sess-1", "created")
        ev = q.get_nowait()
    finally:
        bus.unsubscribe(q)

    assert ev["type"] == "session_changed"
    assert ev["workspace_uuid"] == "ws-1"
    assert ev["session_id"] == "sess-1"
    assert ev["action"] == "created"


def test_publish_session_changed_filtered_by_workspace():
    """其他工作区的订阅者不应收到。"""
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, "ws-other")
    try:
        publish_session_changed("ws-1", "sess-1", "deleted")
        assert q.empty()
    finally:
        bus.unsubscribe(q)