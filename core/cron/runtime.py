"""Cron 运行期标记（轻量模块，避免工具层导入执行器造成循环依赖）。"""

from __future__ import annotations

from contextvars import ContextVar

cron_run_active: ContextVar[bool] = ContextVar("cron_run_active", default=False)


def is_cron_run(session=None) -> bool:
    """当前是否处于 cron 执行：运行期标记（ContextVar）或会话通道 == cron。"""
    if cron_run_active.get():
        return True
    metadata = getattr(session, "metadata", None)
    if not isinstance(metadata, dict):
        return False
    from core.channels import session_marker

    return session_marker(metadata)[0] == "cron"
