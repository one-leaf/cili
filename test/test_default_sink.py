"""core/default_sink.py：agent 工具结果进入全局事件流的规则。

spawn 的结果由子代理卡代表，不进全局流；status/stop/list 是普通回执，
必须发布，否则后台恢复回合在 Web 上收不到回执。
"""

import queue

from core.default_sink import bind_default_sink
from core.event_bus import get_event_bus


def _subscribe(workspace_uuid: str) -> queue.Queue:
    q: queue.Queue = queue.Queue()
    get_event_bus().subscribe(q, workspace_uuid)
    return q


def _drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


class _Runner:
    """带一条 agent tool_use 的 runner 替身，用于判定 action。"""

    def __init__(self, action: str):
        self.messages = [{
            "role": "assistant",
            "content": [{
                "type": "tool_use", "id": "t1", "name": "agent",
                "input": {"action": action, "agent_id": "agent-1"},
            }],
        }]


def _publish(ws: str, action: str, output: str) -> list:
    runner = _Runner(action)
    bind_default_sink(runner, ws, "s1")
    q = _subscribe(ws)
    try:
        runner.default_sink.on_tool_result("agent", output, False, "t1")
        return _drain(q)
    finally:
        get_event_bus().unsubscribe(q)


def test_agent_status_result_published():
    events = _publish("test-default-sink-status", "status", "Runner agent-1 still running.")
    assert [e["type"] for e in events] == ["tool_result"]
    assert events[0]["content"] == "Runner agent-1 still running."


def test_agent_spawn_result_suppressed():
    assert _publish("test-default-sink-spawn", "spawn", '{"exec_id": "exec_1"}') == []
