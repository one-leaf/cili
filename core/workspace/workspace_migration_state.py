"""工作区迁移的运行时状态（迁移中标记 + 迁移前配置备份）。

从 ``core.workspace.workspace_relocation`` 拆出：只被「判断能否开始一轮会话」的模块
（session_registry / cron.executor / web 路由）导入，不应为了一个布尔标记
依赖整个迁移编排模块。编排模块反过来导入这里。

本模块零 core 依赖（只用标准库 + core.paths），不会与任何模块成环。
"""

from __future__ import annotations

import logging
import shutil
import threading
import time
import uuid as uuid_mod
from pathlib import Path

from core import paths

logger = logging.getLogger(__name__)

_MIGRATING: set[str] = set()
_MIGRATING_LOCK = threading.Lock()


def is_workspace_migrating(workspace_uuid: str) -> bool:
    """该工作区是否正在数据迁移（期间拒绝新回合/新 runner）。"""
    with _MIGRATING_LOCK:
        return workspace_uuid in _MIGRATING


def mark_workspace_migrating(workspace_uuid: str) -> None:
    with _MIGRATING_LOCK:
        _MIGRATING.add(workspace_uuid)


def unmark_workspace_migrating(workspace_uuid: str) -> None:
    with _MIGRATING_LOCK:
        _MIGRATING.discard(workspace_uuid)


def backup_migration_config(reason: str) -> Path | None:
    """迁移前备份 setting.json / workspaces.json。

    备份到 ``data/cili/backup/migrations/{时间戳}-{reason}-{随机后缀}/``；
    文件都不存在（全新安装）时返回 None。失败抛 ``OSError``，调用方据此中止迁移。
    """
    sources = [Path(paths.global_config_path()), Path(paths.workspaces_json_path())]
    existing = [path for path in sources if path.is_file()]
    if not existing:
        return None

    stamp = time.strftime("%Y%m%d-%H%M%S")
    target = (
        Path(paths.data_dir()) / "backup" / "migrations"
        / f"{stamp}-{reason}-{uuid_mod.uuid4().hex[:4]}"
    )
    target.mkdir(parents=True, exist_ok=False)
    for path in existing:
        shutil.copy2(path, target / path.name)
    logger.info(f"[migration] 迁移前配置备份: {target}")
    return target
