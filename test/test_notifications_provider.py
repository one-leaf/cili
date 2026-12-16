"""notifications 提供者：message_bus 待读消息排空成一条 user 消息。

原实现是 ``Loop._drain_session_notifications``，P1 第 3 步搬进提供者。
关键语义：可信指令与不可信数据分流包装、单条注入、注入成功才确认消费。
"""

from types import SimpleNamespace

import pytest

from core.agent_mailbox import get_agent_mailbox
from core.kernel import HookBus
from core.runtime.providers import notifications
from core.security.untrusted import TRUSTED_COMMAND_HEADER, UNTRUSTED_DATA_BEGIN


def _runner(sid, master="master-1"):
    return SimpleNamespace(
        _session_id=sid,
        master_session_id=master,
        messages=[],
    )


# 简化的 add_message：直接往 messages 里塞，避免依赖真实 SessionRunner
def _add(self, role, content, meta=None):
    self.messages.append({"role": role, "content": content, "_meta": meta or {}})


@pytest.fixture
def mailbox():
    sid = "test-notif-provider"
    mbus = get_agent_mailbox()
    mbus.register_session(sid, name="notif")
    yield mbus, sid
    mbus.unregister_session(sid)


def _drain(runner):
    runner.add_message = lambda role, content, meta=None: _add(runner, role, content, meta)
    notifications.drain(runner)


def test_no_unread_does_nothing(mailbox):
    _, sid = mailbox
    runner = _runner(sid)
    _drain(runner)
    assert runner.messages == []


def test_untrusted_message_wrapped(mailbox):
    mbus, sid = mailbox
    mbus.send("someone-else", sid, "外部内容")
    runner = _runner(sid)
    _drain(runner)
    assert len(runner.messages) == 1
    msg = runner.messages[0]
    assert msg["_meta"]["background_notification"] is True
    assert UNTRUSTED_DATA_BEGIN in msg["content"]


def test_trusted_command_from_master(mailbox):
    mbus, sid = mailbox
    mbus.send("master-1", sid, "继续执行", message_type="command")
    runner = _runner(sid, master="master-1")
    _drain(runner)
    msg = runner.messages[0]
    assert TRUSTED_COMMAND_HEADER in msg["content"]


def test_single_message_even_with_multiple_parts(mailbox):
    """可信 + 不可信混在一起也只注入一条 user 消息（保住角色交替）。"""
    mbus, sid = mailbox
    mbus.send("master-1", sid, "父指令", message_type="command")
    mbus.send("peer", sid, "外部内容")
    runner = _runner(sid, master="master-1")
    _drain(runner)
    assert len(runner.messages) == 1
    content = runner.messages[0]["content"]
    assert TRUSTED_COMMAND_HEADER in content
    assert UNTRUSTED_DATA_BEGIN in content


def test_consumed_after_injection(mailbox):
    mbus, sid = mailbox
    mbus.send("peer", sid, "内容")
    runner = _runner(sid)
    _drain(runner)
    assert not mbus.has_unread(sid)


def test_second_drain_is_noop(mailbox):
    mbus, sid = mailbox
    mbus.send("peer", sid, "内容")
    runner = _runner(sid)
    _drain(runner)
    _drain(runner)
    assert len(runner.messages) == 1


def test_no_session_id_is_noop():
    runner = SimpleNamespace(_session_id=None, messages=[])
    notifications.drain(runner)
    assert runner.messages == []


def test_registers_pre_step_only():
    """T4.3：turn/start 前移为准入门，通知只挂 agent/pre-step（位于真实输入之后）。"""
    bus = HookBus()
    notifications.register(bus)
    bus.freeze()
    assert bus.has("agent/pre-step")
    assert not bus.has("turn/start")
