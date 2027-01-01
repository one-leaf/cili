"""会话删除的唯一顺序：停编排 → 摘 runner/队列 → 清邮箱 → 删目录。

Web 与其他接入端共用。
"""

from __future__ import annotations

from pathlib import Path

from core.agent_mailbox import get_agent_mailbox

from .pending_lifecycle import cancel_pending_for_runner, wait_runner_idle
from .session import delete_session_dir, session_key
from .session_registry import registry


def purge_session(
    workspace_uuid: str,
    session_id: str,
    sessions_dir: Path,
) -> None:
    """停止并摘除会话的编排/队列/runner，再删目录。"""
    key = session_key(workspace_uuid, session_id)
    from core.turn.turn_queue import turn_queue

    runner = registry.get(key)
    if runner is not None:
        cancel_pending_for_runner(runner, source="delete")
        try:
            runner.stop()
        except Exception:  # noqa: BLE001 —— 停止失败仍继续摘除 / 删除
            pass
        wait_runner_idle(runner, timeout=2.0)
    with registry.lock:
        turn_queue.remove_session(key)
        registry.remove(key)
    # 邮箱按 session_id 分键：不清会让消息与 agent 名字在进程内永久累积
    get_agent_mailbox().unregister_session(session_id)
    delete_session_dir(Path(sessions_dir), session_id)
