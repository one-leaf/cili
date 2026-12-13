"""system 事件位置、turn 级投影与回合意图。"""

from types import SimpleNamespace

from core.session.session import (
    clear_turn_user_intent,
    get_turn_user_intent,
    set_turn_user_intent,
)
from core.session_runner_runtime.conversation import ConversationStore
from core.session_runner_runtime.events import (
    add_system_event,
    flush_pending_system_events,
)


def _runner():
    store = ConversationStore(messages=[])
    return SimpleNamespace(
        messages=store.messages,
        context=store,
        add_message=store.add_message,
    )


class TestAddSystemEvent:
    def test_after_user_appends_system(self):
        runner = _runner()
        runner.add_message("user", "你好")
        add_system_event(runner, "警告", {"loop_warning": True})

        assert runner.messages[-1]["role"] == "system"
        assert runner.messages[-1]["content"] == "警告"
        assert runner.messages[-1]["_meta"]["loop_warning"] is True

    def test_after_unflushed_system_merges(self):
        runner = _runner()
        runner.add_message("user", "你好")
        add_system_event(runner, "第一条", {"budget": "warn"})
        add_system_event(runner, "第二条", {"context_warning": True})

        systems = [m for m in runner.messages if m["role"] == "system"]
        assert len(systems) == 1
        assert "第一条" in systems[0]["content"] and "第二条" in systems[0]["content"]
        assert systems[0]["_meta"]["context_warning"] is True

    def test_after_assistant_waits_then_flushes(self):
        runner = _runner()
        runner.add_message("user", "你好")
        runner.add_message("assistant", "答复")
        add_system_event(runner, "警告", {"loop_warning": True})

        assert not any(m["role"] == "system" for m in runner.messages)
        assert runner.context.messages is runner.messages

        runner.add_message("user", [{"type": "tool_result", "tool_use_id": "t", "content": "ok"}])
        flush_pending_system_events(runner)

        assert runner.messages[-1]["role"] == "system"
        assert runner.messages[-1]["content"] == "警告"

    def test_flushed_tail_system_is_not_rewritten(self):
        runner = _runner()
        runner.add_message("user", "你好")
        runner.messages.append({
            "role": "system", "content": "旧环境",
            "_meta": {"seq": 1, "dynamic_context": "baseline"},
        })
        add_system_event(runner, "警告", {"loop_warning": True})

        # 已落盘 system 不并入，改为待发
        assert runner.messages[-1]["content"] == "旧环境"
        assert not any(m["role"] == "system" and "警告" in str(m["content"])
                       for m in runner.messages)


class TestTurnScopeProjection:
    def _messages(self):
        return [
            {"role": "user", "content": "旧请求", "_meta": {}},
            {"role": "system", "content": "旧警告", "_meta": {"loop_warning": True, "scope": "turn"}},
            {"role": "assistant", "content": "旧答复", "_meta": {}},
            {"role": "user", "content": "新请求", "_meta": {}},
            {"role": "system", "content": "新警告", "_meta": {"loop_warning": True, "scope": "turn"}},
        ]

    def test_older_turn_events_dropped(self):
        store = ConversationStore(messages=self._messages())
        view = store.get_messages_with_header()
        assert [m["content"] for m in view] == ["旧请求", "旧答复", "新请求", "新警告"]

    def test_agent_wrapup_survives_turn_projection(self):
        """autonomous 没有真实 user 边界：wrapup 提示不能被 turn 投影丢掉。"""
        messages = self._messages() + [
            {"role": "user", "content": "收尾提示", "_meta": {"agent_wrapup": True}},
        ]
        store = ConversationStore(messages=messages)
        view = store.get_messages_with_header()
        assert view[-1]["content"] == "收尾提示"

    def test_autonomous_pinned_boundary(self):
        messages = [
            {"role": "system", "content": "旧警告", "_meta": {"scope": "turn"}},
            {"role": "user", "content": "任务", "_meta": {"pinned": True}},
            {"role": "assistant", "content": "做", "_meta": {}},
            {"role": "system", "content": "当前警告", "_meta": {"scope": "turn"}},
        ]
        store = ConversationStore(messages=messages)
        view = store.get_messages_with_header()
        assert view[0]["content"] == "任务"
        assert view[-1]["content"] == "当前警告"


class TestTurnUserIntent:
    def test_matches_current_turn_only(self):
        session = SimpleNamespace(metadata={})
        set_turn_user_intent(session, "t1", "部署到生产")
        assert get_turn_user_intent(session, "t1") == ["部署到生产"]
        assert get_turn_user_intent(session, "t2") == []

        clear_turn_user_intent(session)
        assert get_turn_user_intent(session, "t1") == []
