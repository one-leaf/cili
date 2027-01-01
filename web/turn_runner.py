"""Web 后台回合启动器。

Web 的回合不再由 HTTP 响应 generator 持有：路由返回 ack 后，本模块在
专用 executor 里跑 ``execute_turn``，输出全部经 ``runner.default_sink`` 发到
EventBus。认领权随任务走，``finally`` 里释放认领、补齐 ``turn_complete`` 并
泵下一批排队消息。

``_pump_queue`` / ``_start_pump`` 原先住在 ``routes_chat``；下沉到这里是为了
让 ``routes_chat`` 与 ``routes_ask_user`` 共用，同时避免循环 import。
"""

from __future__ import annotations

import asyncio
import logging
from functools import partial
from typing import Callable

from core.approval.approval_cards import find_pending_ask_user
from core.event_bus import get_event_bus
from core.stream_executor import get_stream_executor
from core.turn.turn_dispatch import PreparedTurn, execute_turn
from core.turn.turn_queue import QueuedTurn, merge_queued_turns, turn_queue
from core.workflows.sessions import (
    PANEL_WORKFLOW_MISSING_MESSAGE,
    panel_workflow_missing,
)
from web.deps import _claim_session_run, _release_session_run, registry

logger = logging.getLogger(__name__)

# 后台任务强引用：asyncio 只持弱引用，无人引用会被 GC 中断。
_TURN_TASKS: set[asyncio.Task] = set()


def _delivery_payload(items: list[QueuedTurn]) -> dict:
    """合并批次的投递事件载荷（避免请求级帧与全局事件两处漂移）。"""
    return {
        "item_ids": [it.item_id for it in items],
        "merged_count": len(items),
        "content": "\n\n".join(it.content for it in items if it.content),
        "interfaces": [it.interface for it in items],
        "has_images": any(it.has_images for it in items),
        "created_at": items[0].created_at,
    }


def _publish(runner, event: dict) -> None:
    """补上 workspace/session 后发到 EventBus；总线失败只记日志。"""
    event.setdefault("workspace_uuid", getattr(runner, "workspace_uuid", "") or "")
    event.setdefault("session_id", getattr(runner, "current_session_id", "") or "")
    try:
        get_event_bus().publish(event)
    except Exception:  # noqa: BLE001 —— 广播失败不影响回合
        logger.debug("[turn-runner] 事件发布失败", exc_info=True)


def _publish_ask_user_answered(runner, tool_use_id: str, answer: str) -> None:
    """关闭提问/审批卡：与旧请求级帧同形，前端无需改渲染键。"""
    _publish(runner, {
        "type": "tool_result",
        "tool": "ask_user",
        "content": answer,
        "is_error": False,
        "tool_use_id": tool_use_id,
    })


def _publish_error(runner, message: str) -> None:
    _publish(runner, {"type": "error", "content": message})


def _run_turn_sync(
    runner,
    prepared: PreparedTurn,
    key: str,
    *,
    interface: str = "web",
    on_ask_user_answered: Callable[[str, str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> None:
    """同步执行一个回合；调用方负责放进 executor。

    ``turn_complete`` 绝大多数由 ``SessionRunner.run`` 的 finally 经
    ``default_sink`` 发出；aborted 早返回与 run 前异常不会走到那里，所以
    这里用 ``_turn_complete_seq`` 判断是否需要补一次。
    """
    before = getattr(runner, "_turn_complete_seq", 0)
    set_iface = getattr(runner, "set_turn_interface", None)

    def _on_ask(tool_use_id: str, answer: str) -> None:
        _publish_ask_user_answered(runner, tool_use_id, answer)
        if on_ask_user_answered is not None:
            on_ask_user_answered(tool_use_id, answer)

    def _on_error(message: str) -> None:
        _publish_error(runner, message)
        if on_error is not None:
            on_error(message)

    try:
        if panel_workflow_missing(
                getattr(runner, "workspace_uuid", "") or "",
                getattr(getattr(runner, "session", None), "metadata", None)):
            _publish_error(runner, PANEL_WORKFLOW_MISSING_MESSAGE)
            return
        if set_iface is not None:
            set_iface(interface)
        execute_turn(
            prepared,
            runner.default_sink,
            on_ask_user_answered=_on_ask,
            on_error=_on_error,
        )
    except Exception as e:  # noqa: BLE001 —— execute_turn 已处理模型异常；这里是兜底
        logger.exception("[turn-runner] 回合执行失败")
        _publish_error(runner, str(e))
        raise
    finally:
        if set_iface is not None:
            set_iface(None)
        _release_session_run(key)
        if getattr(runner, "_turn_complete_seq", 0) == before:
            sink = getattr(runner, "default_sink", None)
            if sink is not None:
                sink.on_turn_complete()
        _pump_queue(key)


def _on_task_done(task: asyncio.Task) -> None:
    _TURN_TASKS.discard(task)
    if task.cancelled():
        return
    exc = task.exception()
    if exc is not None:
        logger.error(
            "[turn-runner] 后台任务异常: %s",
            exc,
            exc_info=(type(exc), exc, exc.__traceback__),
        )


def start_turn(
    runner,
    prepared: PreparedTurn,
    key: str,
    *,
    interface: str = "web",
    on_ask_user_answered: Callable[[str, str], None] | None = None,
    on_error: Callable[[str], None] | None = None,
) -> asyncio.Task:
    """在专用 executor 里启动一个后台回合；调用方必须已持有 claim。"""
    loop = asyncio.get_running_loop()

    async def _run() -> None:
        await loop.run_in_executor(
            get_stream_executor(),
            partial(
                _run_turn_sync,
                runner,
                prepared,
                key,
                interface=interface,
                on_ask_user_answered=on_ask_user_answered,
                on_error=on_error,
            ),
        )

    task = asyncio.create_task(_run())
    _TURN_TASKS.add(task)
    task.add_done_callback(_on_task_done)
    return task


def _pump_queue(key: str) -> None:
    """上一回合结束后的后台泵：空闲、未暂停、无待答 ask_user 时启动下一批。

    ``claim`` 是原子闸门：拿不到执行权说明本回合正被另一个任务驱动，直接退出。
    """
    if turn_queue.is_paused(key) or not turn_queue.has_items(key):
        return
    runner = registry.get(key)
    if runner is None:
        return
    if find_pending_ask_user(runner.session):
        return
    try:
        from core.pending.lookup import has_live_pending
        if has_live_pending(runner):
            return
    except Exception:  # noqa: BLE001 —— 检查失败按旧逻辑继续
        pass
    if not _claim_session_run(key):
        return

    claimed = True
    try:
        items = turn_queue.drain_batch(key)
        if not items:
            return
        user_input, meta, extra_messages = merge_queued_turns(items)
        prepared = PreparedTurn(
            runner=runner,
            mode="run",
            user_input=user_input,
            meta=meta,
            extra_messages=extra_messages,
        )
        sink = getattr(runner, "default_sink", None)
        if sink is not None:
            sink.on_user_message(_delivery_payload(items))
        # _run_turn_sync 自己在 finally 里释放认领并递归泵下一轮。
        claimed = False
        _run_turn_sync(
            runner,
            prepared,
            key,
            on_error=lambda _msg: turn_queue.pause(key, "error"),
        )
    except Exception:  # noqa: BLE001 —— 后台泵失败只暂停，不冒泡到路由
        logger.exception("[queue] 后台泵执行失败")
        turn_queue.pause(key, "error")
    finally:
        if claimed:
            _release_session_run(key)


def _start_pump(key: str) -> None:
    """在专用线程池里启动后台泵（不阻塞路由协程）。"""
    async def _run() -> None:
        await asyncio.get_running_loop().run_in_executor(
            get_stream_executor(), _pump_queue, key
        )

    task = asyncio.create_task(_run())
    _TURN_TASKS.add(task)
    task.add_done_callback(_on_task_done)
