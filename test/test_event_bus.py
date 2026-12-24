"""测试全局事件总线（EventBus）——发布订阅、过滤、并发、积压丢弃。"""

import queue
from concurrent.futures import ThreadPoolExecutor

from core.event_bus import EventBus, get_event_bus


class TestEventBus:
    """事件总线单元测试"""

    def test_subscribe_publish_unsubscribe(self):
        """基本流：订阅后收到事件，退订后不再收到"""
        bus = EventBus()
        q = queue.Queue()
        bus.subscribe(q)
        bus.publish({"type": "text", "content": "hello"})
        assert q.get(timeout=1)["type"] == "text"
        bus.unsubscribe(q)
        bus.publish({"type": "text", "content": "after"})
        assert q.empty()

    def test_workspace_session_filter(self):
        """按 workspace_uuid / session_id 过滤"""
        bus = EventBus()
        q_ws1_s1 = queue.Queue()
        bus.subscribe(q_ws1_s1, "ws1", "s1")
        q_all = queue.Queue()
        bus.subscribe(q_all)
        q_ws2 = queue.Queue()
        bus.subscribe(q_ws2, "ws2")

        bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1", "content": "a"})
        bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s2", "content": "b"})
        bus.publish({"type": "text", "workspace_uuid": "ws2", "session_id": "s1", "content": "c"})

        # 双过滤订阅者只收 ws1/s1
        assert q_ws1_s1.get(timeout=1)["content"] == "a"
        assert q_ws1_s1.empty()
        # 无过滤订阅者收到全部
        contents = sorted(q_all.get(timeout=1)["content"] for _ in range(3))
        assert contents == ["a", "b", "c"]
        # 单过滤订阅者只收 ws2
        assert q_ws2.get(timeout=1)["content"] == "c"
        assert q_ws2.empty()

    def test_allow_types_bypass_session_filter(self):
        """allow_types 内的事件类型不受 session 过滤（跨会话工作区级变更）"""
        bus = EventBus()
        q = queue.Queue()
        bus.subscribe(q, "ws1", "s1", allow_types={"workflow_changed"})

        bus.publish({"type": "workflow_changed", "workspace_uuid": "ws1",
                     "workflow_id": "wf"})
        bus.publish({"type": "text", "workspace_uuid": "ws1",
                     "session_id": "s2", "content": "other"})
        bus.publish({"type": "text", "workspace_uuid": "ws1",
                     "session_id": "s1", "content": "mine"})

        assert q.get(timeout=1)["type"] == "workflow_changed"
        assert q.get(timeout=1)["content"] == "mine"
        assert q.empty()

    def test_broadcast_bypasses_workspace_filter(self):
        """broadcast 事件跨工作区到达，但仍受 session 过滤与 allow_types 约束"""
        bus = EventBus()
        q_ws1 = queue.Queue()
        bus.subscribe(q_ws1, "ws1", "s1", allow_types={"inbox_changed"})
        q_ws2 = queue.Queue()
        bus.subscribe(q_ws2, "ws2", "s2", allow_types={"inbox_changed"})

        bus.publish({"type": "inbox_changed", "broadcast": True, "action": "created"})
        assert q_ws1.get(timeout=1)["action"] == "created"
        assert q_ws2.get(timeout=1)["action"] == "created"

        # broadcast 不绕过 session 过滤：未列入 allow_types 的普通事件仍被丢弃
        bus.publish({"type": "text", "broadcast": True, "session_id": "other"})
        assert q_ws1.empty()

    def test_publish_no_subscriber(self):
        """无订阅者时 publish 无副作用"""
        bus = EventBus()
        bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1"})

    def test_subscribed_workspaces(self):
        """订阅者工作区集合 + 是否存在全局订阅（供定时快照推送判断）。"""
        bus = EventBus()
        q1, q2, q3 = queue.Queue(), queue.Queue(), queue.Queue()
        bus.subscribe(q1, "ws1")
        bus.subscribe(q2, "ws1")
        bus.subscribe(q3)

        workspaces, has_global = bus.subscribed_workspaces()
        assert workspaces == {"ws1"}
        assert has_global is True

        bus.unsubscribe(q3)
        workspaces, has_global = bus.subscribed_workspaces()
        assert workspaces == {"ws1"}
        assert has_global is False

        bus.unsubscribe(q1)
        bus.unsubscribe(q2)
        workspaces, has_global = bus.subscribed_workspaces()
        assert workspaces == set()
        assert has_global is False

    def test_concurrent_publish(self):
        """并发 publish 不丢事件（Lock 保护 + put_nowait）"""
        bus = EventBus()
        q = queue.Queue()
        bus.subscribe(q)
        N = 200

        def worker(i):
            bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1", "i": i})

        with ThreadPoolExecutor(max_workers=8) as ex:
            list(ex.map(worker, range(N)))

        received = {q.get(timeout=2)["i"] for _ in range(N)}
        assert len(received) == N

    def test_queue_full_discard(self):
        """订阅者积压满时静默丢弃，不阻塞发布线程"""
        bus = EventBus()
        q = queue.Queue(maxsize=2)
        bus.subscribe(q)
        for _ in range(2):
            bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1"})
        # 溢出事件静默丢弃（不抛异常）
        bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1"})
        assert q.qsize() == 2

    def test_control_event_evicts_streaming_delta(self):
        """队列满时控制事件挤掉最老的流式增量，保证 turn_complete 不被静默丢弃。"""
        bus = EventBus()
        q = queue.Queue(maxsize=3)
        bus.subscribe(q, "ws1", "s1")
        for _ in range(3):
            bus.publish({"type": "text", "workspace_uuid": "ws1", "session_id": "s1"})

        bus.publish({"type": "turn_complete", "workspace_uuid": "ws1", "session_id": "s1"})

        types = [q.get_nowait()["type"] for _ in range(q.qsize())]
        assert types == ["text", "text", "turn_complete"]

    def test_control_event_not_evicted(self):
        """只淘汰流式增量：全是控制事件时仍按原行为丢弃新事件。"""
        bus = EventBus()
        q = queue.Queue(maxsize=2)
        bus.subscribe(q, "ws1", "s1")
        bus.publish({"type": "queue_update", "workspace_uuid": "ws1", "session_id": "s1"})
        bus.publish({"type": "queue_update", "workspace_uuid": "ws1", "session_id": "s1"})

        bus.publish({"type": "turn_complete", "workspace_uuid": "ws1", "session_id": "s1"})

        assert q.qsize() == 2

    def test_get_event_bus_singleton(self):
        """模块级单例"""
        assert get_event_bus() is get_event_bus()
