"""动态上下文：baseline 写入、旧会话 overlay、diff 与 pending 环境。"""

from types import SimpleNamespace

import pytest

from core import dynamic_context as dc
from core.session import SessionStore, read_jsonl


def _runner(session):
    return SimpleNamespace(
        session=session,
        context=SimpleNamespace(
            get_messages_with_header=lambda: session.get_valid_messages(),
        ),
        workspace_uuid="ws",
        cwd=".",
        _build_user_layer_blocks=lambda: [
            {"type": "text", "text": "<project_instructions>规则</project_instructions>"}
        ],
    )


@pytest.fixture
def session(tmp_path):
    sessions_dir = tmp_path / "sessions"
    sessions_dir.mkdir()
    return SessionStore.create_new_session(sessions_dir, "S")


def _stub(monkeypatch, *, user=("<system-reminder>记忆</system-reminder>",),
          system=("ENV",)):
    monkeypatch.setattr(
        dc, "gather",
        lambda runner: {"user_blocks": list(user), "system_blocks": list(system)},
    )
    monkeypatch.setattr(dc, "_environment_text", lambda runner: system[0] if system else "")


class TestEnsureBaseline:
    def test_new_session_writes_baseline_before_flush(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        runner = _runner(session)

        dc.ensure_baseline(runner)

        first = session.messages[0]
        assert [b["text"] for b in first["content"]] == [
            "<system-reminder>记忆</system-reminder>",
            "<project_instructions>规则</project_instructions>",
            "你好",
        ]
        assert first["_meta"]["injected_blocks"] == [0, 1]
        assert first["_meta"]["user_layer_blocks"] == [1]
        assert first["_meta"]["real_input_block"] == 2
        env = session.messages[1]
        assert env["role"] == "system"
        assert env["content"] == "ENV"
        assert env["_meta"]["dynamic_kind"] == "environment"
        assert session.metadata["dynamic_context"]["system_blocks"] == ["ENV"]

    def test_environment_goes_after_attachment_messages(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        session.add_message(
            "user",
            [{"type": "text", "text": "<ide_opened_file>a.py</ide_opened_file>"}],
            meta={"attachment": {"path": "a.py"}, "separate": True},
        )
        dc.ensure_baseline(_runner(session))

        assert session.messages[1]["_meta"]["attachment"]["path"] == "a.py"
        assert session.messages[2]["role"] == "system"
        assert session.messages[2]["content"] == "ENV"

    def test_baseline_survives_save(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        dc.ensure_baseline(_runner(session))
        session.save(force=True)

        line = read_jsonl(session.session_dir / "messages.jsonl")[0]
        assert line["meta"]["injected_blocks"] == [0, 1]
        assert line["meta"]["user_layer_blocks"] == [1]
        assert line["meta"]["real_input_block"] == 2

    def test_old_session_uses_read_only_overlay(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "旧输入")
        session.save(force=True)
        before = session.messages[0]["content"]
        lines_before = len(read_jsonl(session.session_dir / "messages.jsonl"))
        runner = _runner(session)

        dc.ensure_baseline(runner)

        # 原消息与 jsonl 不变
        assert session.messages[0]["content"] == before
        assert len(read_jsonl(session.session_dir / "messages.jsonl")) == lines_before
        overlay = dc.overlay_messages(runner)
        assert overlay[0]["content"][0]["text"].startswith("<system-reminder>记忆")
        assert overlay[0]["content"][-1]["text"] == "旧输入"
        assert overlay[0]["_meta"]["injected_blocks"] == [0, 1]
        assert overlay[0]["_meta"]["user_layer_blocks"] == [1]
        assert overlay[1]["role"] == "system"
        assert overlay[1]["content"] == "ENV"

    def test_overlay_sees_messages_added_mid_turn(self, session, monkeypatch):
        """旧会话 overlay 不能缓存整份列表：回合中途新增的消息必须立即可见。"""
        _stub(monkeypatch)
        session.add_message("user", "旧输入")
        session.save(force=True)
        runner = _runner(session)
        dc.ensure_baseline(runner)

        before = len(dc.overlay_messages(runner))
        session.add_message("assistant", "好的")
        session.add_message("user", [{"type": "tool_result", "tool_use_id": "t1", "content": "ok"}])
        after = dc.overlay_messages(runner)

        assert len(after) == before + 2
        assert after[-2]["role"] == "assistant"
        assert after[-1]["content"][0]["type"] == "tool_result"

    def test_overlay_mutation_does_not_touch_session(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", [{"type": "text", "text": "旧输入",
                                      "_meta": {"attachment": {"path": "a.py"}}}])
        session.save(force=True)
        runner = _runner(session)
        dc.ensure_baseline(runner)

        overlay = dc.overlay_messages(runner)
        for block in overlay[0]["content"]:
            block.pop("_meta", None)

        assert session.messages[0]["content"][0]["_meta"]["attachment"]["path"] == "a.py"


class TestSyncDiff:
    def test_user_diff_appended_and_snapshot_updated(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        runner = _runner(session)
        dc.ensure_baseline(runner)
        session.add_message("assistant", "好的")

        _stub(monkeypatch, user=("<system-reminder>记忆 v2</system-reminder>",))
        dc.sync_diff(runner)

        last = session.messages[-1]
        assert last["role"] == "user"
        assert last["_meta"]["dynamic_context"] == "diff"
        assert "记忆 v2" in last["content"][0]["text"]
        assert session.metadata["dynamic_context"]["user_blocks"] == [
            "<system-reminder>记忆 v2</system-reminder>"
        ]

    def test_system_diff_pending_then_inserted_after_next_user(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        runner = _runner(session)
        dc.ensure_baseline(runner)
        session.add_message("assistant", "好的")

        _stub(monkeypatch, system=("ENV v2",))
        dc.sync_diff(runner)
        assert session.metadata["pending_system_diff"] == "ENV v2"

        session.add_message("user", "下一句")
        dc.ensure_baseline(runner)

        assert "pending_system_diff" not in session.metadata
        system_msgs = [m for m in session.messages if m.get("role") == "system"]
        assert system_msgs[-1]["content"] == "ENV v2"


class TestEnsureBaselineRecovery:
    def test_missing_snapshot_is_rebuilt(self, session, monkeypatch):
        """分支/导入会话带 baseline 消息但没带 metadata 快照：补建，diff 才能恢复。"""
        _stub(monkeypatch)
        session.add_message("user", [
            {"type": "text", "text": "<system-reminder>记忆</system-reminder>"},
            {"type": "text", "text": "你好"},
        ], meta={"injected_blocks": [0], "real_input_block": 1})
        runner = _runner(session)

        assert not session.metadata.get("dynamic_context")
        dc.ensure_baseline(runner)

        assert session.metadata["dynamic_context"]["user_blocks"] == [
            "<system-reminder>记忆</system-reminder>"
        ]


class TestClearState:
    def test_clear_removes_snapshot_and_overlay(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        runner = _runner(session)
        dc.ensure_baseline(runner)
        assert session.metadata.get("dynamic_context")

        dc.clear_state(runner)

        assert "dynamic_context" not in session.metadata
        assert getattr(runner, "_overlay_blocks", None) is None

    def test_clear_with_session_only(self, session):
        """未加载 runner（撤销走磁盘路径）时只清会话 metadata。"""
        session.metadata["dynamic_context"] = {"user_blocks": []}
        dc.clear_state(session=session)
        assert "dynamic_context" not in session.metadata


class TestTurnBoundary:
    def test_trailing_system_moves_to_pending(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        session.save(force=True)
        session.add_message("system", "环境 v2",
                            meta={"dynamic_context": "diff", "dynamic_kind": "environment"})
        runner = _runner(session)

        dc.prepare_turn_boundary(runner)

        assert session.messages[-1]["_meta"]["valid"] is False
        assert session.metadata["pending_system_diff"] == "环境 v2"

    def test_pending_env_inserted_after_next_user(self, session, monkeypatch):
        _stub(monkeypatch)
        session.add_message("user", "你好")
        session.save(force=True)
        session.add_message("system", "旧提示",
                            meta={"loop_warning": True, "scope": "turn"})
        runner = _runner(session)
        dc.prepare_turn_boundary(runner)

        session.add_message("user", "下一句")
        dc.insert_pending_system(session, session.messages)

        assert session.messages[-1]["role"] == "system"
        assert session.messages[-1]["content"] == "旧提示"
        assert "pending_system_events" not in session.metadata
