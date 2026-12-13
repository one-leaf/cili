"""EventBus 输出端测试：正文/思考/工具事件、retry_clear 与回合结束信号。

请求级 SSE 层已删除；这些路径统一由 ``core.default_sink`` 发布到 EventBus，
Web 页面通过 ``/api/events`` 消费。
"""

import queue
from types import SimpleNamespace

from core.session.base_session_runner import RETRY_CLEAR_SENTINEL
from core.event_bus import get_event_bus
from web.deps import _bind_default_sink


def _drain(q: queue.Queue) -> list:
    out = []
    while True:
        try:
            out.append(q.get_nowait())
        except queue.Empty:
            return out


def _bind(workspace_uuid="ws", session_id="sess"):
    bus = get_event_bus()
    q: queue.Queue = queue.Queue()
    bus.subscribe(q, workspace_uuid, session_id)
    runner = SimpleNamespace(
        default_sink=None, sink=None,
        workspace_uuid=workspace_uuid, current_session_id=session_id,
    )
    _bind_default_sink(runner, workspace_uuid, session_id)
    return bus, q, runner


class TestDefaultSinkEvents:
    def test_text_thinking_tool_events_publish(self):
        bus, q, runner = _bind()
        try:
            runner.default_sink.on_text("hello")
            runner.default_sink.on_thinking("hmm")
            # 用只读工具：写类工具（bash/write/edit）的结果还会广播 files_changed
            runner.default_sink.on_tool_call("grep", {"pattern": "x"}, "t1")
            runner.default_sink.on_tool_result("grep", "out", False, "t1")

            events = _drain(q)
            assert [e["type"] for e in events] == [
                "text", "thinking", "tool_use", "tool_result",
            ]
            assert all(e["workspace_uuid"] == "ws" for e in events)
            assert all(e["session_id"] == "sess" for e in events)
        finally:
            bus.unsubscribe(q)

    def test_todo_write_result_carries_todos(self, monkeypatch):
        """实时任务清单：todo_write 的结果事件带 todos（请求级 sink 退役后迁移）。"""
        todos = [{"content": "步骤一", "status": "pending"}]
        monkeypatch.setattr(
            "core.default_sink.get_todos_from_session", lambda *a, **kw: todos)
        bus, q, runner = _bind("ws-todo", "sess-todo")
        try:
            runner.default_sink.on_tool_result("todo_write", "ok", False, "t1")
            events = _drain(q)
        finally:
            bus.unsubscribe(q)

        result = [e for e in events if e["type"] == "tool_result"]
        assert result and result[0]["todos"] == todos

    def test_retry_sentinel_is_control_event(self):
        """413 重试的清理信号是控制事件，不得作为正文广播。"""
        bus, q, runner = _bind()
        try:
            runner.default_sink.on_text(RETRY_CLEAR_SENTINEL)
            events = _drain(q)
            assert len(events) == 1
            assert events[0]["type"] == "retry_clear"
            assert events[0]["session_id"] == "sess"
        finally:
            bus.unsubscribe(q)

    def test_turn_complete_carries_turn_id_and_increments_seq(self):
        bus, q, runner = _bind()
        try:
            runner.current_turn_id = "turn-1"
            runner.default_sink.on_turn_complete()
            runner.default_sink.on_turn_complete()

            events = _drain(q)
            assert [e["type"] for e in events] == ["turn_complete", "turn_complete"]
            assert events[0]["turn_id"] == "turn-1"
            assert runner._turn_complete_seq == 2
        finally:
            bus.unsubscribe(q)

    def test_turn_complete_filtered_by_session(self):
        """事件按 session 过滤：其他会话的订阅者不应收到。"""
        bus = get_event_bus()
        q: queue.Queue = queue.Queue()
        bus.subscribe(q, "ws-turn", "other-session")
        try:
            runner = SimpleNamespace(
                default_sink=None, sink=None,
                workspace_uuid="ws-turn", current_session_id="sess-turn",
            )
            _bind_default_sink(runner, "ws-turn", "sess-turn")
            runner.default_sink.on_turn_complete()
            assert q.empty()
        finally:
            bus.unsubscribe(q)

    def test_turn_complete_delivers_web_files(self, tmp_path):
        """前台 Web 回合：default_sink 在 turn_complete 前补 file 事件与卡片。"""
        from core import outbox

        bus = get_event_bus()
        q: queue.Queue = queue.Queue()
        added = []
        (tmp_path / "report.pdf").write_bytes(b"x")
        assert outbox.enqueue_file("ws-turn:sess-turn", str(tmp_path / "report.pdf"))
        runner = SimpleNamespace(
            default_sink=None, sink=None,
            workspace_uuid="ws-turn", current_session_id="sess-turn",
            cwd=str(tmp_path),
            session=SimpleNamespace(
                add_message=lambda role, content, meta=None, flush=False: added.append(meta)),
        )
        _bind_default_sink(runner, "ws-turn", "sess-turn")
        bus.subscribe(q, "ws-turn", "sess-turn")
        try:
            runner.default_sink.on_turn_complete()
            events = _drain(q)
        finally:
            bus.unsubscribe(q)

        assert [e["type"] for e in events] == ["file", "turn_complete"]
        assert events[0]["name"] == "report.pdf"
        assert added and "file_card" in added[0]