"""定时任务投递冲刷：在 ``turn/end`` 安全边界落盘运行中暂存的 cron 投递。

目标会话正在执行（已认领）时，cron 投递不直接改 runner 的共享 messages
（会插在 assistant(tool_use) 与 user(tool_result) 之间），而是暂存到
``session.metadata["pending_cron_deliveries"]``；回合结束且无待答卡片时
由本钩子统一落盘。
"""

from __future__ import annotations

import logging

from core.kernel import HookBus
from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)


def flush(runner, outcome: str = "") -> None:
    """把该会话暂存的 cron 投递写入历史（等待外部输入时跳过）。"""
    ctx = as_turn_context(runner)
    if ctx.mode != "interactive":
        return
    if outcome == "awaiting":
        return
    session = ctx.session
    if session is None:
        return
    try:
        from core.cron.delivery import flush_pending

        flush_pending(session, ctx.workspace_uuid)
    except Exception:  # noqa: BLE001 —— 投递冲刷失败不得影响回合收尾
        logger.exception("[cron-delivery] turn/end 冲刷暂存投递失败")


def register(bus: HookBus) -> None:
    def on_turn_end(state, status: str = "", summary: str = "", outcome: str = "", **kw) -> None:
        flush(state, outcome)

    bus.on("turn/end", on_turn_end)
