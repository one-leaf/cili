"""回合异常终止提示：在 ``turn/end(status=error)`` 时落盘一条 error_notice 消息。

「只有完全退出循环才需要」：重试、工具失败等循环内错误不会触发本钩子；
只有循环以 error 退出（LLM 重试耗尽、恢复回合异常等）才写提示。
消息带 created_at，前端经 ``turn_complete`` 重拉历史后显示「错误: <原因>」
气泡及其时间。只处理 interactive（master）会话——worker/lite 的失败由子代理
卡片展示；新回合与各类恢复路径（审批看门狗、后台通知、队列泵）统一覆盖。
"""

from __future__ import annotations

import logging

from core.kernel import HookBus
from core.kernel.turn_context import as_turn_context

logger = logging.getLogger(__name__)


def notify(runner, summary: str = "") -> None:
    """把循环异常退出落盘为 error_notice 消息（不进入 LLM 上下文）。"""
    ctx = as_turn_context(runner)
    if ctx.mode != "interactive":
        return
    try:
        from core.turn.turn_dispatch import persist_turn_error

        persist_turn_error(ctx.host, summary)
    except Exception:  # noqa: BLE001 —— 提示落盘失败不得掩盖原始异常
        logger.exception("[error-notice] 写入回合错误提示失败")


def register(bus: HookBus) -> None:
    def on_turn_end(state, status: str = "", summary: str = "", **kw) -> None:
        if status == "error":
            notify(state, summary)

    bus.on("turn/end", on_turn_end)
