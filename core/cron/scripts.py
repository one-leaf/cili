"""内置脚本任务：由 cron 以确定性 Python 直接执行（不走 agent 回合）。

仅 ``managed=true`` 的种子任务可用（入口在代码中注册，job.json 只能引用名字）。
脚本函数返回本次运行的中文摘要文本；返回空串表示无事可做、不生成通知。
"""

from __future__ import annotations

import logging
from typing import Callable

logger = logging.getLogger(__name__)


def memory_consolidation() -> str:
    """整合各工作区 memory journal，并对启用了 Git 的工作区自动提交/同步。"""
    from core.memory.memory_pipeline import run_consolidation
    from core.paths import SYSTEM_WORKSPACE_UUID
    from core.ws.workspace_git import auto_commit_workspace
    from core.ws.workspace_migration_state import is_workspace_migrating
    from core.ws.workspaces import load_workspaces_index, memory_enabled

    entries = [
        entry for entry in load_workspaces_index()
        if entry.get("uuid") and entry.get("uuid") != SYSTEM_WORKSPACE_UUID
    ]
    names = {
        str(entry["uuid"]): str(entry.get("workspace_name") or entry["uuid"])
        for entry in entries
    }
    lines: list[str] = []

    # 1. 记忆整合（run_consolidation 在 journal 无 pending 记录时不调 lite 模型）
    for entry in entries:
        uuid = str(entry["uuid"])
        # 每个工作区操作前实时复查迁移状态，运行中途开始的迁移也能避开
        if is_workspace_migrating(uuid) or not memory_enabled(uuid):
            continue
        try:
            item = run_consolidation(uuid)
        except Exception as exc:  # noqa: BLE001 —— 单工作区失败不影响其他工作区
            logger.warning("[cron-script] 工作区 %s 记忆整合失败: %s", names[uuid], exc)
            lines.append(f"- {names[uuid]}: 记忆整合失败：{exc}")
            continue
        if item.get("error"):
            logger.warning(
                "[cron-script] 工作区 %s 记忆整合失败: %s", names[uuid], item["error"]
            )
            lines.append(f"- {names[uuid]}: 记忆整合失败：{item['error']}")
            continue
        processed = int(item.get("processed") or 0)
        pending_after = int(item.get("pending_after") or 0)
        if processed <= 0 and pending_after <= 0:
            continue
        applied = [a for a in (item.get("applied") or []) if isinstance(a, dict)]
        stores = sum(1 for a in applied if a.get("op") == "store")
        updates = sum(1 for a in applied if a.get("op") == "update")
        others = max(0, len(applied) - stores - updates)
        archived = len(item.get("archived") or [])
        lines.append(
            f"- {names[uuid]}: 整合 {processed} 条（新建 {stores}、更新 {updates}、其他 {others}），"
            f"归档 {archived}，待整合 {pending_after}"
        )

    # 2. Git 自动提交与同步（与回合后钩子同一函数，工作区未开启 Git 则跳过）
    for entry in entries:
        uuid = str(entry["uuid"])
        if not entry.get("git_enabled") or is_workspace_migrating(uuid):
            continue
        try:
            ok, message = auto_commit_workspace(
                uuid,
                sync_remote=True,
                user_text="定时任务：记忆整合与自动同步",
            )
        except Exception as exc:  # noqa: BLE001 —— 单工作区失败不影响其他工作区
            ok, message = False, str(exc)
        message = str(message or "").strip()
        if not ok:
            logger.warning(
                "[cron-script] 工作区 %s Git 同步失败: %s", names[uuid], message
            )
            lines.append(f"- {names[uuid]}: Git 同步失败：{message}")
        elif message and message != "无变更" and not message.startswith("仅会话记录变更"):
            lines.append(f"- {names[uuid]}: Git {message}")

    if not lines:
        return ""
    return "记忆整合与 Git 同步完成：\n" + "\n".join(lines)


SCRIPTS: dict[str, Callable[[], str]] = {
    "memory_consolidation": memory_consolidation,
}
SCRIPT_NAMES = frozenset(SCRIPTS)


def get_script(name: str) -> Callable[[], str] | None:
    return SCRIPTS.get(name)
