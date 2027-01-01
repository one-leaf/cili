"""会话生命周期中的待答取消助手（删除 / revert / clear / 迁移冻结共用）。

只依赖 core.pending 的薄查找与 hub 公开方法，不 import web / 接入端。
"""

from __future__ import annotations

import logging
import time
from pathlib import Path

logger = logging.getLogger(__name__)


def cancel_pending_for_runner(
    runner,
    *,
    outcome: str = "cancelled",
    source: str = "cancel",
) -> int:
    """取消并唤醒 runner 上全部 live pending；同时让活动协调器停止准入。"""
    if runner is None:
        return 0
    hub = getattr(runner, "pending_hub", None)
    if hub is None:
        key = str(getattr(runner, "pending_session_key", "") or "")
        if key:
            try:
                from core.pending.lookup import get_hub

                hub = get_hub(key)
            except Exception:  # noqa: BLE001 —— 查找失败按无待答处理
                hub = None
    # 先让协调器停止准入，再取消待答唤醒等待者：否则取消期间被放行的下一组
    # 工具可能在删除 / 撤销 / 迁移冻结过程中继续执行。
    coord = getattr(runner, "_active_tool_coordinator", None)
    stop = getattr(coord, "request_stop", None) if coord is not None else None
    if callable(stop):
        try:
            stop()
        except Exception:  # noqa: BLE001
            logger.debug("[pending-lifecycle] 停止协调器失败", exc_info=True)
    count = 0
    cancel_all = getattr(hub, "cancel_all", None) if hub is not None else None
    if callable(cancel_all):
        try:
            count = int(cancel_all(outcome=outcome, source=source) or 0)
        except Exception:  # noqa: BLE001 —— 取消失败不阻断生命周期操作
            logger.debug("[pending-lifecycle] 取消失败不阻断生命周期操作", exc_info=True)
    return count


def cancel_pending_for_store_path(
    session_dir: Path | str,
    *,
    outcome: str = "cancelled",
    source: str = "cancel",
) -> int:
    """按会话目录取消 live hub 中的待答，并清掉磁盘上的 pending.json。"""
    if not session_dir:
        return 0
    from core.pending.lookup import all_hubs
    from core.pending.store import pending_path

    target = pending_path(session_dir)
    count = 0
    for hub in all_hubs():
        try:
            if hub.store_path != target:
                continue
            count += int(hub.cancel_all(outcome=outcome, source=source) or 0)
        except Exception:  # noqa: BLE001 —— 单个 hub 失败不影响其它
            logger.debug("[pending-lifecycle] 按目录取消待答失败", exc_info=True)
    try:
        target.unlink(missing_ok=True)
    except OSError:
        logger.debug("[pending-lifecycle] 清理 pending.json 失败: %s", target, exc_info=True)
    return count


def wait_runner_idle(runner, timeout: float = 2.0) -> bool:
    """限时等待 runner 退出运行态（取消 pending 后收尾）。"""
    if runner is None:
        return True
    checker = getattr(runner, "is_running", None)
    if not callable(checker):
        return True
    deadline = time.monotonic() + max(0.0, float(timeout))
    while time.monotonic() < deadline:
        try:
            if not checker():
                return True
        except Exception:  # noqa: BLE001 —— 检查失败按空闲处理
            return True
        time.sleep(0.02)
    try:
        return not bool(checker())
    except Exception:  # noqa: BLE001
        return True


__all__ = [
    "cancel_pending_for_runner",
    "cancel_pending_for_store_path",
    "wait_runner_idle",
]
