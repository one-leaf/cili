"""事件总线 - 跨会话/线程的轻量级 pub-sub，供全局 SSE 事件流订阅。

worker 子 agent 消息与工具输出实时事件由后台线程 publish，前端通过
GET /api/events 的全局 SSE 流消费。总线只做广播与过滤，不持久化；
断线期间丢失的事件由前端"重连/展开时全量重拉"兜底（见 web/static/sse-client.js）。
"""

from __future__ import annotations

import queue
import threading
from typing import Any

# 控制类事件：丢了会让界面停在错误状态（一直「运行中」/ 队列条不消失）。
# 订阅队列满时优先挤掉一条旧的流式事件给它们腾位置。
CONTROL_EVENT_TYPES = frozenset({
    "turn_complete", "queue_update", "user_message", "retry_clear",
    "file", "error", "session_start", "session_complete", "agent_run_settled",
    "files_changed", "inbox_changed", "session_changed", "workflow_changed",
    "session_activity", "session_status", "session_context", "pending_update",
})

# 流式增量：可以安全丢弃（前端按 offset 补拉 / 回合结束重拉）
_STREAMING_EVENT_TYPES = frozenset({
    "text", "thinking", "tool_output", "tool_use", "tool_result", "session_progress",
})


def _evict_one_streaming(q: queue.Queue) -> bool:
    """队列满时删除一条最早的流式事件，为控制事件腾位；返回是否腾出空位。

    持 ``q.mutex``（put/get 用的同一把锁）直接操作内部 deque：不会与消费
    线程的取出交错，也不会打乱剩余事件的顺序。只淘汰流式增量——控制事件
    同样宝贵，丢任何一条都可能让界面停在错误状态。
    """
    mutex = getattr(q, "mutex", None)
    inner = getattr(q, "queue", None)
    if mutex is None or inner is None:
        return False
    with mutex:
        for idx, item in enumerate(inner):
            if isinstance(item, dict) and item.get("type") in _STREAMING_EVENT_TYPES:
                del inner[idx]
                return True
    return False


class EventBus:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        # queue.Queue -> (workspace 过滤, session 过滤, 放行类型)；以 queue 为 key
        # 便于 unsubscribe 精确移除；None 表示不过滤该维度。
        # allow_types 内的事件类型不受 session 过滤（如 workflow_changed 等
        # 跨会话变更），过滤在投递侧完成，避免无关高频事件挤占订阅队列。
        self._subscribers: dict[
            queue.Queue, tuple[str | None, str | None, frozenset[str]]] = {}

    def subscribe(
        self,
        q: queue.Queue,
        workspace_uuid: str | None = None,
        session_id: str | None = None,
        allow_types: set[str] | frozenset[str] | None = None,
    ) -> queue.Queue:
        with self._lock:
            self._subscribers[q] = (workspace_uuid, session_id,
                                    frozenset(allow_types or ()))
        return q

    def unsubscribe(self, q: queue.Queue) -> None:
        with self._lock:
            self._subscribers.pop(q, None)

    def subscribed_workspaces(self) -> tuple[set[str], bool]:
        """当前订阅者涉及的工作区集合，以及是否存在不按工作区过滤的订阅。

        供服务端定时快照推送判断「哪些工作区有页面在看」，无订阅者时不计算。
        """
        with self._lock:
            subs = list(self._subscribers.values())
        return (
            {ws for ws, _, _ in subs if ws is not None},
            any(ws is None for ws, _, _ in subs),
        )

    def publish(self, event: dict[str, Any]) -> None:
        ws = event.get("workspace_uuid")
        sid = event.get("session_id")
        etype = event.get("type")
        broadcast = bool(event.get("broadcast"))
        with self._lock:
            items = list(self._subscribers.items())
        if not items:
            return
        for q, (sub_ws, sub_sid, sub_types) in items:
            # broadcast：全局事件（如收件箱变更）跳过 workspace 过滤；
            # session 过滤与 allow_types 仍照常生效。
            if not broadcast and sub_ws is not None and sub_ws != ws:
                continue
            if sub_sid is not None and sub_sid != sid and etype not in sub_types:
                continue
            try:
                q.put_nowait(event)
            except queue.Full:
                # 订阅者积压：控制事件先淘汰一条最老的流式增量再试一次；
                # 流式增量本身可丢（前端按 offset 补拉 / 回合结束重拉）
                if (etype in CONTROL_EVENT_TYPES and _evict_one_streaming(q)):
                    try:
                        q.put_nowait(event)
                    except queue.Full:
                        pass


_event_bus = EventBus()


def get_event_bus() -> EventBus:
    return _event_bus
