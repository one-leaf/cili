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
    clear_context_warnings,
    flush_pending_system_events,
    prepare_turn_boundary,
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


class TestSystemEventAnchoring:
    """新格式 system 事件用 after_id 锚定最后 user，重载时重排回目标之后。"""

    @staticmethod
    def _session_runner(tmp_path):
        from core.session.session import SessionStore, is_message_in_context

        sm = SessionStore.create_new_session(tmp_path, "事件锚定")
        return sm, SimpleNamespace(
            session=sm,
            messages=sm.messages,
            context=SimpleNamespace(is_message_in_context=is_message_in_context),
            add_message=lambda role, content, meta=None: sm.add_message(
                role, content, meta=meta
            ),
            is_message_in_context=is_message_in_context,
        )

    def test_add_system_event_records_after_id(self, tmp_path):
        sm, runner = self._session_runner(tmp_path)
        runner.add_message("user", "你好")
        uid = sm.messages[-1]["_meta"]["id"]
        add_system_event(runner, "警告", {"loop_warning": True})
        sys_msg = sm.messages[-1]
        assert sys_msg["role"] == "system"
        assert sys_msg["_meta"]["after_id"] == uid

    def test_pending_flush_anchors_last_user(self, tmp_path):
        sm, runner = self._session_runner(tmp_path)
        runner.add_message("user", "第一问")
        runner.add_message("assistant", "答复")
        add_system_event(runner, "警告", {"loop_warning": True})
        assert sm.metadata["pending_system_events"]
        runner.add_message("user", "第二问")
        uid = sm.messages[-1]["_meta"]["id"]
        flush_pending_system_events(runner)
        sys_msg = sm.messages[-1]
        assert sys_msg["role"] == "system"
        assert sys_msg["_meta"]["after_id"] == uid

    def test_after_id_reorders_on_reload(self, tmp_path):
        from core.session.session import MESSAGES_FILE, SessionStore, read_jsonl
        from core.session.session_format import format_message_line

        sm, runner = self._session_runner(tmp_path)
        runner.add_message("user", "第一问")
        runner.add_message("assistant", "答复")
        runner.add_message("user", "第二问")
        uid = sm.messages[0]["_meta"]["id"]
        sm.save()
        # 模拟 system 行落在文件末尾（带 after_id 锚定第一条 user）
        line = format_message_line({
            "role": "system", "content": "锚定警告",
            "_meta": {"id": "sys_anchor", "after_id": uid, "loop_warning": True},
        }, 99)
        with open(sm.session_dir / MESSAGES_FILE, "a", encoding="utf-8") as f:
            import json
            f.write(json.dumps(line, ensure_ascii=False) + "\n")
        assert len(read_jsonl(sm.session_dir / MESSAGES_FILE)) == 4
        loaded = SessionStore.load_session(sm.session_id, tmp_path)
        assert loaded is not None
        assert [m["role"] for m in loaded.messages] == [
            "user", "system", "assistant", "user",
        ]
        assert loaded.messages[1]["content"] == "锚定警告"

    def test_prepare_turn_boundary_records_invalidated_id(self, tmp_path):
        sm, runner = self._session_runner(tmp_path)
        runner.add_message("user", "你好")
        runner.add_message(
            "system", "旧警告", {"loop_warning": True, "scope": "turn"}
        )
        sys_id = sm.messages[-1]["_meta"]["id"]
        prepare_turn_boundary(runner)
        assert sm.messages[-1]["_meta"]["valid"] is False
        assert sys_id in sm.get_context_state()["invalidated_ids"]
        assert sm.metadata["pending_system_events"][-1]["text"] == "旧警告"

    def test_clear_context_warnings_records_invalidated_ids(self, tmp_path):
        sm, runner = self._session_runner(tmp_path)
        runner.add_message("user", "你好")
        runner.add_message("user", "[context] warn", {"context_warning": True})
        warn_id = sm.messages[-1]["_meta"]["id"]
        assert clear_context_warnings(runner) == 1
        assert sm.messages[-1]["_meta"]["valid"] is False
        assert warn_id in sm.get_context_state()["invalidated_ids"]
        # 重复清理不重复计数，也不重复记 id
        assert clear_context_warnings(runner) == 0
        assert sm.get_context_state()["invalidated_ids"].count(warn_id) == 1
