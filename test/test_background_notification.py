"""shell/python 后台任务完成通知。

回归背景：bash 工具描述此前宣称「完成后自动通知」，但 shell 后台任务
实际没有任何通知路径，模型只能 `sleep` / 反复 `action=read` 轮询。
这里验证完成后确实投递了会话通知，并触发恢复回调。
"""

import time

import pytest

from core.agent_mailbox import get_agent_mailbox
from core.tools import get_tool_by_name
from core.tools.background import BackgroundTaskManager


class _Session:
    """最小会话句柄：后台任务只读 session_id。"""

    def __init__(self, session_id: str, master_session_id: str = ""):
        self.session_id = session_id
        self.master_session_id = master_session_id


def _wait(cond, timeout=15.0):
    deadline = time.time() + timeout
    while time.time() < deadline:
        if cond():
            return True
        time.sleep(0.05)
    return False


@pytest.fixture
def bg_session():
    """注册一个临时会话邮箱，测试结束后清理任务与邮箱。"""
    sid = "test-bg-notify-session"
    mbus = get_agent_mailbox()
    mbus.register_session(sid, name="bg-notify")
    saved = dict(BackgroundTaskManager._tasks)
    yield sid
    BackgroundTaskManager._tasks.clear()
    BackgroundTaskManager._tasks.update(saved)
    mbus.unregister_session(sid)


def _start_bash(tools, sid, command):
    tool = get_tool_by_name(tools, "bash")
    tool.session = _Session(sid)
    completed = []
    tool.on_background_complete = lambda task_id, status: completed.append((task_id, status))
    result = tool.execute(action="run", command=command, run_in_background=True)
    assert not result.error
    return tool, result, completed


def _task_id(output: str) -> str:
    for line in output.splitlines():
        if line.startswith("Task ID:"):
            return line.split(":", 1)[1].strip()
    raise AssertionError(f"no Task ID in {output!r}")


def test_completion_notification_sent(tools, bg_session):
    """后台命令结束后，会话邮箱收到一条带任务号与退出码的通知。"""
    tool, result, completed = _start_bash(tools, bg_session, "echo notify-hello")
    task_id = _task_id(result.output)

    mbus = get_agent_mailbox()
    assert _wait(lambda: mbus.has_unread(bg_session)), "command finished but no notification"

    msgs = mbus.receive(bg_session)
    text = "\n".join(m["content"] for m in msgs)
    assert task_id in text
    assert "后台任务完成" in text
    assert "notify-hello" in text          # 输出末尾预览
    assert "exit code 0" in text
    assert "sleep" in text                 # 明确劝退 sleep 轮询

    assert _wait(lambda: bool(completed)), "on_background_complete not fired"
    assert completed[0][0] == task_id


def test_auto_resume_suppressed_for_user_kill(tools, bg_session):
    """用户主动 kill 的任务不触发恢复回调（通知仍留在邮箱）。"""
    tool, result, completed = _start_bash(tools, bg_session, "sleep 30")
    task_id = _task_id(result.output)

    tool.execute(action="kill", task_id=task_id)

    mbus = get_agent_mailbox()
    assert _wait(lambda: mbus.has_unread(bg_session)), "kill should still notify"
    # 给回调线程留出时间：若错误触发也应在这段时间内可见
    time.sleep(0.5)
    assert completed == []


def test_read_still_running_discourages_polling(tools):
    """read 一个仍在跑的任务：回执要提示会通知、别再轮询。"""
    sid = "test-bg-read-poll"
    mbus = get_agent_mailbox()
    mbus.register_session(sid)
    saved = dict(BackgroundTaskManager._tasks)
    try:
        tool, result, _ = _start_bash(tools, sid, "sleep 30")
        task_id = _task_id(result.output)
        read = tool.execute(action="read", task_id=task_id)
        assert "still running" in read.output
        assert "notified automatically" in read.output
        tool.execute(action="kill", task_id=task_id)
    finally:
        BackgroundTaskManager._tasks.clear()
        BackgroundTaskManager._tasks.update(saved)
        mbus.unregister_session(sid)


def test_started_result_tells_model_not_to_poll(tools, bg_session):
    """启动回执必须写明「完成会通知、不要 sleep/read 轮询」。"""
    tool, result, _ = _start_bash(tools, bg_session, "sleep 30")
    task_id = _task_id(result.output)
    try:
        assert "notified automatically" in result.output
        assert "do NOT poll" in result.output
    finally:
        tool.execute(action="kill", task_id=task_id)


def test_worker_notification_returns_to_worker(tools):
    """worker/lite 的后台任务：通知投给创建者自己，而不是 master。

    owner_session_id 返回 master_session_id（后台任务按根会话聚合），但完成
    通知必须回到 worker 自己的队列，否则 worker 永远看不到 "completed"。
    """
    worker_id, master_id = "test-bg-worker", "test-bg-master"
    mbus = get_agent_mailbox()
    mbus.register_session(worker_id)
    mbus.register_session(master_id)
    saved = dict(BackgroundTaskManager._tasks)
    try:
        tool = get_tool_by_name(tools, "bash")
        tool.session = _Session(worker_id, master_session_id=master_id)
        tool.on_background_complete = None
        result = tool.execute(action="run", command="echo worker-hello", run_in_background=True)
        task_id = _task_id(result.output)

        assert _wait(lambda: mbus.has_unread(worker_id)), "worker did not get its notification"
        assert not mbus.has_unread(master_id), "notification leaked to master"

        text = "\n".join(m["content"] for m in mbus.receive(worker_id))
        assert task_id in text and "worker-hello" in text
    finally:
        BackgroundTaskManager._tasks.clear()
        BackgroundTaskManager._tasks.update(saved)
        mbus.unregister_session(worker_id)
        mbus.unregister_session(master_id)
