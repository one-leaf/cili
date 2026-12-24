"""会话实时状态的服务端定时推送（替代前端轮询）。

原先 Web 前端有三个 setInterval 定时抓取：
- 侧栏会话活动（/sessions/activity）
- 当前会话运行态与队列（/status）
- 上下文占用（/context）

现在由服务端每 ``TICK_SECONDS`` 计算一次快照，仅在内容变化时发布到
EventBus，经已有的 ``/api/events`` SSE 流推给页面。只对存在 SSE 订阅者的
工作区计算；无页面连接时不做任何工作。
"""

from __future__ import annotations

import asyncio
import logging
import time

from core.event_bus import get_event_bus
from core.session import session_control
from core.session.session import split_session_key
from core.tools.background import BackgroundTaskManager
from web.routes_chat import (
    build_session_context_payload,
    build_session_status_payload,
)

logger = logging.getLogger(__name__)

TICK_SECONDS = 2.0          # 活动 / 状态检测节拍
CONTEXT_MIN_INTERVAL = 4.0  # 运行中会话的上下文重算间隔（与原 4s 轮询一致）


class StateBroadcaster:
    """定时比较实时状态快照，变化才广播。"""

    def __init__(self, tick_seconds: float = TICK_SECONDS,
                 context_min_interval: float = CONTEXT_MIN_INTERVAL):
        self.tick_seconds = tick_seconds
        self.context_min_interval = context_min_interval
        self._activity: dict[str, dict] = {}
        self._status: dict[str, dict[str, dict]] = {}
        self._context: dict[str, dict[str, dict]] = {}
        self._context_at: dict[str, dict[str, float]] = {}
        self._task: asyncio.Task | None = None

    # ---- 生命周期（由 web_api.lifespan 调用）----

    def start(self) -> None:
        if self._task is not None and not self._task.done():
            return
        self._task = asyncio.create_task(self._run())

    async def stop(self) -> None:
        task = self._task
        self._task = None
        if task is None:
            return
        task.cancel()
        try:
            await task
        except (asyncio.CancelledError, Exception):
            pass

    async def _run(self) -> None:
        while True:
            try:
                await self.tick()
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 单次失败不终止推送循环
                logger.exception("[state-push] 状态推送失败")
            await asyncio.sleep(self.tick_seconds)

    # ---- 单次快照 ----

    async def tick(self) -> None:
        bus = get_event_bus()
        workspaces, has_global = bus.subscribed_workspaces()
        if has_global:
            workspaces = workspaces | self._active_workspaces()
        self._prune(workspaces)
        for ws in workspaces:
            try:
                await self._tick_workspace(bus, ws)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 单个工作区失败不影响其他工作区
                logger.debug("[state-push] 工作区 %s 快照失败", ws, exc_info=True)

    @staticmethod
    def _active_workspaces() -> set[str]:
        """全局订阅（无 workspace 过滤）时需要覆盖的活跃工作区。"""
        from core.session.session_registry import registry
        workspaces = {
            split_session_key(key)[0] for key in registry.keys() if ":" in key
        }
        workspaces |= BackgroundTaskManager.active_workspace_ids()
        return workspaces

    def _prune(self, workspaces: set[str]) -> None:
        for cache in (self._activity, self._status, self._context, self._context_at):
            for ws in list(cache):
                if ws not in workspaces:
                    cache.pop(ws, None)

    async def _tick_workspace(self, bus, ws: str) -> None:
        activity = session_control.activity_map(ws)
        prev_activity = self._activity.get(ws, {})
        self._activity[ws] = activity
        if activity != prev_activity:
            bus.publish({
                "type": "session_activity",
                "workspace_uuid": ws,
                "activity": activity,
            })

        # 状态：活跃会话 + 上次跟踪过的会话（停跑时补发最终快照后移除）
        prev_status = self._status.get(ws, {})
        activity_ids = set(activity)
        current_status: dict[str, dict] = {}
        for sid in sorted(activity_ids | set(prev_status)):
            payload = build_session_status_payload(ws, sid)
            if prev_status.get(sid) != payload:
                bus.publish({
                    "type": "session_status",
                    "workspace_uuid": ws,
                    "session_id": sid,
                    **payload,
                })
            if sid in activity_ids:
                current_status[sid] = payload
        self._status[ws] = current_status

        # 上下文：仅运行中的会话，按 CONTEXT_MIN_INTERVAL 节流；停跑时补发最终快照
        running_ids = {sid for sid, st in current_status.items() if st.get("running")}
        prev_ctx = self._context.setdefault(ws, {})
        prev_at = self._context_at.setdefault(ws, {})
        now = time.monotonic()
        for sid in sorted(set(prev_ctx) | running_ids):
            is_running = sid in running_ids
            if is_running:
                due = sid not in prev_ctx or (
                    now - prev_at.get(sid, 0) >= self.context_min_interval
                )
                if not due:
                    continue
            try:
                report = await asyncio.to_thread(
                    build_session_context_payload, ws, sid
                )
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 —— 会话可能刚被删除/尚无 runner
                logger.debug(
                    "[state-push] 上下文快照失败 %s/%s", ws, sid, exc_info=True
                )
                if not is_running:
                    prev_ctx.pop(sid, None)
                    prev_at.pop(sid, None)
                continue
            if prev_ctx.get(sid) != report:
                bus.publish({
                    "type": "session_context",
                    "workspace_uuid": ws,
                    "session_id": sid,
                    "context": report,
                })
            if is_running:
                prev_ctx[sid] = report
                prev_at[sid] = now
            else:
                prev_ctx.pop(sid, None)
                prev_at.pop(sid, None)


broadcaster = StateBroadcaster()


def start_state_push() -> None:
    broadcaster.start()


async def stop_state_push() -> None:
    await broadcaster.stop()