"""Tests for turn_hooks 的自动标题调度（触发条件与写回语义）。"""

from types import SimpleNamespace
from unittest.mock import patch

import pytest

from core.session.session import TITLE_SOURCE_AUTO, TITLE_SOURCE_USER
from core.turn.turn_hooks import _generate_and_apply_title, _schedule_title_generation


def _user(text="hi"):
    return {"role": "user", "content": text, "_meta": {}}


def _assistant(text="ok"):
    return {"role": "assistant", "content": text, "_meta": {}}


class _FakeSession:
    def __init__(self, *, name="新会话", messages=None, metadata=None):
        self.session_id = "sid"
        self.name = name
        self.messages = messages if messages is not None else [_user(), _assistant()]
        self.metadata = metadata if metadata is not None else {}
        self.saves = 0
        # 记录「落盘时磁盘上的名字」，验证广播发生在落盘之后
        self.persisted_name = None
        self.events = []

    def rename(self, new_name):
        self.name = new_name

    def save(self, force=False):
        self.saves += 1
        self.persisted_name = self.name
        self.events.append(("save", self.name))


_LAST_RUNNER: list = []


def _runner(session, *, role="master", workspace_uuid="ws", sid="sid"):
    runner = SimpleNamespace(
        role=role,
        session=session,
        workspace_uuid=workspace_uuid,
        current_session_id=sid,
        is_running=lambda: False,
    )
    _LAST_RUNNER[:] = [runner]
    return runner


@pytest.fixture(autouse=True)
def fake_registry():
    """默认让 registry.get 返回最近构造的 runner（模拟「仍在注册表中」）。"""
    _LAST_RUNNER[:] = []
    with patch(
        "core.session.session_registry.registry.get",
        side_effect=lambda key: _LAST_RUNNER[0] if _LAST_RUNNER else None,
    ) as get:
        yield get


class _ImmediateThread:
    """把线程替换成同步执行，避免测试里等后台线程。"""

    instances = []

    def __init__(self, target=None, args=(), kwargs=None, daemon=None):
        self._target, self._args, self._kwargs = target, args, kwargs or {}
        _ImmediateThread.instances.append(self)

    def start(self):
        self._target(*self._args, **self._kwargs)


@pytest.fixture
def immediate_threads():
    _ImmediateThread.instances = []
    with patch("threading.Thread", _ImmediateThread):
        yield _ImmediateThread


class TestScheduleGating:
    def test_non_master_role_skipped(self, immediate_threads):
        _schedule_title_generation(_runner(_FakeSession(), role="worker"))
        assert immediate_threads.instances == []

    def test_user_renamed_session_skipped(self, immediate_threads):
        sm = _FakeSession(metadata={"title_source": TITLE_SOURCE_USER})
        _schedule_title_generation(_runner(sm))
        assert immediate_threads.instances == []

    def test_more_than_three_user_messages_skipped(self, immediate_threads):
        msgs = [_user(), _assistant()] * 4  # 4 条真实用户输入
        _schedule_title_generation(_runner(_FakeSession(messages=msgs)))
        assert immediate_threads.instances == []

    def test_compacted_history_still_counts_toward_cap(self, immediate_threads):
        # 压缩后老消息 valid=False：按「是否在上下文」计数会掉回 3 以内，
        # 让封顶每压缩一次就被重置。累计口径必须仍然拦住。
        msgs = [
            {"role": "user", "content": f"u{i}", "_meta": {"valid": False}}
            for i in range(4)
        ] + [_user(), _assistant()]
        _schedule_title_generation(_runner(_FakeSession(messages=msgs)))
        assert immediate_threads.instances == []

    def test_same_message_count_skipped(self, immediate_threads):
        sm = _FakeSession()
        sm.metadata["title_msg_count"] = len(sm.messages)
        _schedule_title_generation(_runner(sm))
        assert immediate_threads.instances == []

    def test_synthetic_user_messages_do_not_count(self, immediate_threads):
        # 摘要/附件等合成 user 消息不计入「真实用户输入」
        msgs = [
            {"role": "user", "content": "hi", "_meta": {}},
            {"role": "user", "content": "附件", "_meta": {"attachment": True}},
            {"role": "user", "content": "注入", "_meta": {"dynamic_context": True}},
        ]
        _schedule_title_generation(_runner(_FakeSession(messages=msgs)))
        assert len(immediate_threads.instances) == 1

    def test_happy_path_schedules_thread(self, immediate_threads):
        _schedule_title_generation(_runner(_FakeSession()))
        assert len(immediate_threads.instances) == 1


class TestApplyTitle:
    def test_writes_title_auto_and_broadcasts(self):
        sm = _FakeSession()
        order = []

        def _save(force=False):
            sm.saves += 1
            order.append("save")

        sm.save = _save
        with patch("core.session.session_title.generate_title", return_value="修复图片污染"), \
             patch("core.session.session_events.publish_session_changed",
                   side_effect=lambda *a: order.append("publish")) as publish:
            _generate_and_apply_title(_runner(sm))
        assert sm.name == "修复图片污染"
        assert sm.metadata["title_source"] == TITLE_SOURCE_AUTO
        assert sm.metadata["title_msg_count"] == len(sm.messages)
        publish.assert_called_once_with("ws", "sid", "renamed")
        # 广播必须在落盘之后：列表对非运行会话是纯读 meta.json 的
        assert order == ["save", "publish"]

    def test_unchanged_title_does_not_broadcast(self):
        sm = _FakeSession(
            name="修复图片污染",
            metadata={"title_source": TITLE_SOURCE_AUTO},
        )
        with patch("core.session.session_title.generate_title", return_value="修复图片污染"), \
             patch("core.session.session_events.publish_session_changed") as publish:
            _generate_and_apply_title(_runner(sm))
        publish.assert_not_called()
        # 仍要记下 title_msg_count，避免同内容重复调用
        assert sm.metadata["title_msg_count"] == len(sm.messages)
        assert sm.saves == 1

    def test_no_title_does_not_save(self):
        sm = _FakeSession()
        with patch("core.session.session_title.generate_title", return_value=None):
            _generate_and_apply_title(_runner(sm))
        assert sm.name == "新会话"
        assert "title_msg_count" not in sm.metadata
        assert sm.saves == 0

    def test_derived_placeholder_name_not_passed_as_current(self):
        sm = _FakeSession(name="新会话")
        seen = {}

        def _fake(runner, *, current_title=""):
            seen["current"] = current_title
            return "标题"

        with patch("core.session.session_title.generate_title", side_effect=_fake):
            _generate_and_apply_title(_runner(sm))
        assert seen["current"] == ""

    def test_msg_count_snapshot_not_post_generation_length(self):
        # 生成期间新进来的消息不能被记进 title_msg_count，否则它们永远
        # 没有参与标题生成的机会（增量去重会永久跳过）
        sm = _FakeSession()

        def _fake(runner, *, current_title=""):
            # 模拟生成期间队列泵进来的新消息
            sm.messages.append(_assistant("新回合产生的内容"))
            return "标题"

        with patch("core.session.session_title.generate_title", side_effect=_fake), \
             patch("core.session.session_events.publish_session_changed"):
            _generate_and_apply_title(_runner(sm))
        # 生成前快照是 2 条；生成期间涨到 3 条
        assert sm.metadata["title_msg_count"] == 2
        assert len(sm.messages) == 3

    def test_skips_write_when_runner_evicted(self, fake_registry):
        sm = _FakeSession()
        runner = _runner(sm)
        _LAST_RUNNER[:] = []  # 已被 LRU 淘汰：registry 里查不到
        with patch("core.session.session_title.generate_title", return_value="标题"), \
             patch("core.session.session_events.publish_session_changed") as publish:
            _generate_and_apply_title(runner)
        assert sm.name == "新会话"
        assert sm.saves == 0
        publish.assert_not_called()

    def test_skips_write_when_new_turn_started(self):
        sm = _FakeSession()
        runner = _runner(sm)
        runner.is_running = lambda: True
        with patch("core.session.session_title.generate_title", return_value="标题"), \
             patch("core.session.session_events.publish_session_changed") as publish:
            _generate_and_apply_title(runner)
        assert sm.name == "新会话"
        assert "title_msg_count" not in sm.metadata
        assert sm.saves == 0
        publish.assert_not_called()

    def test_auto_title_is_passed_as_current(self):
        sm = _FakeSession(name="旧标题", metadata={"title_source": TITLE_SOURCE_AUTO})
        seen = {}

        def _fake(runner, *, current_title=""):
            seen["current"] = current_title
            return "新标题"

        with patch("core.session.session_title.generate_title", side_effect=_fake):
            _generate_and_apply_title(_runner(sm))
        assert seen["current"] == "旧标题"
