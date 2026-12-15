"""记忆服务编排：回合后提取调度、开关读取、全工作区整合。"""

from __future__ import annotations

import logging
import threading
import time
from pathlib import Path
from typing import Callable

from core.paths import SYSTEM_WORKSPACE_UUID
from core.ws.workspaces import get_workspace_data_dir, load_workspaces_index

from .memory_pipeline import (
    run_consolidation,
    run_extraction,
    run_summary_refresh,
    write_basic_summary,
)

logger = logging.getLogger(__name__)

_SUMMARY_TTL_SECONDS = 24 * 3600
_SUMMARY_RETRY_SECONDS = 6 * 3600
_refreshing: set[str] = set()
_refreshing_guard = threading.Lock()
# 摘要生成失败（校验不通过/模型异常）后的退避：避免每个回合都重试一次 LLM。
_summary_failed_at: dict[str, float] = {}

def schedule_extraction(workspace_uuid: str, session_id: str, messages: list[dict]) -> threading.Thread:
    """在后台守护线程中触发提取（web 回合结束后钩子）。不阻塞 SSE 流。"""
    def _run() -> None:
        try:
            run_extraction(workspace_uuid, session_id, messages)
        except Exception:
            logger.exception("memory extraction failed for session %s", session_id)

    thread = threading.Thread(target=_run, name="memory-extract", daemon=True)
    thread.start()
    return thread


def _iter_workspace_uuids() -> list[str]:
    """扫描 workspaces.json 中带 .cili/memory/ 的工作区 uuid（排除 system）。"""
    uuids: list[str] = []
    try:
        for entry in load_workspaces_index():
            uuid = entry.get("uuid", "")
            if uuid == SYSTEM_WORKSPACE_UUID:
                continue
            if (get_workspace_data_dir(uuid) / "memory").is_dir():
                uuids.append(uuid)
    except OSError:
        pass
    return uuids


def cleanup_legacy_index() -> int:
    """旧 MEMORY.md 已废弃：备份到 backup/memory-v4-<stamp>/ 后删除。幂等。"""
    import re
    import shutil
    from datetime import datetime

    from core.paths import data_dir

    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    uuids = [SYSTEM_WORKSPACE_UUID]
    try:
        uuids += [entry.get("uuid", "") for entry in load_workspaces_index()]
    except OSError:
        pass

    removed = 0
    seen: set[str] = set()
    for uuid in uuids:
        if not uuid or uuid in seen:
            continue
        seen.add(uuid)
        try:
            ws_data = get_workspace_data_dir(uuid)
        except Exception:
            continue
        for path in (
            ws_data / "memory" / "MEMORY.md",
            ws_data / "cache" / "memory" / "MEMORY.md",
        ):
            if not path.is_file():
                continue
            try:
                rel = path.relative_to(ws_data)
            except ValueError:
                rel = Path("MEMORY.md")
            key = re.sub(r"[^A-Za-z0-9_.-]+", "_", uuid)
            dest = data_dir() / "backup" / f"memory-v4-{stamp}" / key / rel
            try:
                dest.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(path, dest)
                path.unlink()
                removed += 1
            except OSError:
                logger.warning("legacy memory index cleanup failed: %s", path, exc_info=True)
    if removed:
        logger.info("removed %d legacy MEMORY.md file(s)", removed)
    return removed


from core.ws.workspaces import memory_enabled  # noqa: E402,F401 —— 重导出：调用点与测试 patch 点保持在此


def _entries_latest_mtime(memory_dir: Path) -> float:
    latest = 0.0
    entries = memory_dir / "entries"
    if entries.is_dir():
        for path in entries.rglob("*.md"):
            try:
                latest = max(latest, path.stat().st_mtime)
            except OSError:
                continue
    return latest


def summary_needs_refresh(memory_dir: str | Path) -> bool:
    """本机详细摘要缺失、超过 TTL、或落后于 entries 时返回 True。"""
    from .memory_paths import resolve_existing

    path = resolve_existing(str(memory_dir), "summary.md")
    if not path.is_file():
        return True
    mtime = path.stat().st_mtime
    if time.time() - mtime > _SUMMARY_TTL_SECONDS:
        return True
    return _entries_latest_mtime(Path(memory_dir)) > mtime


_SUMMARY_CHECK_AT: dict[tuple[str, str], float] = {}
_SUMMARY_CHECK_INTERVAL_SECONDS = 30.0


def ensure_summary(workspace_uuid: str) -> None:
    """启动/回合后兜底：确保共享基础摘要存在，并按 TTL 后台重建详细摘要。"""
    if not workspace_uuid or not memory_enabled(workspace_uuid):
        return
    memory_dir = get_workspace_data_dir(workspace_uuid) / "memory"
    check_key = (workspace_uuid, str(memory_dir))
    now = time.time()
    if now - _SUMMARY_CHECK_AT.get(check_key, 0) < _SUMMARY_CHECK_INTERVAL_SECONDS:
        return
    _SUMMARY_CHECK_AT[check_key] = now
    try:
        from .memory_store import MemoryStore
        store = MemoryStore(str(memory_dir))
        shared = get_workspace_data_dir(workspace_uuid) / "config" / "memory" / "basic-summary.json"
        if not shared.is_file():
            write_basic_summary(store, workspace_uuid)
    except Exception:
        logger.warning("ensure basic summary failed for workspace %s", workspace_uuid, exc_info=True)
        return

    if not summary_needs_refresh(memory_dir):
        return
    failed_at = _summary_failed_at.get(workspace_uuid, 0)
    if time.time() - failed_at < _SUMMARY_RETRY_SECONDS:
        return

    with _refreshing_guard:
        if workspace_uuid in _refreshing:
            return
        _refreshing.add(workspace_uuid)

    def _run() -> None:
        try:
            result = run_summary_refresh(workspace_uuid)
            if not (result or {}).get("written"):
                _summary_failed_at[workspace_uuid] = time.time()
                logger.warning("summary refresh produced no valid summary for workspace %s",
                               workspace_uuid)
            else:
                _summary_failed_at.pop(workspace_uuid, None)
        except Exception:
            _summary_failed_at[workspace_uuid] = time.time()
            logger.warning("summary refresh failed for workspace %s", workspace_uuid, exc_info=True)
        finally:
            with _refreshing_guard:
                _refreshing.discard(workspace_uuid)

    threading.Thread(target=_run, name="memory-summary", daemon=True).start()


def consolidate_all(consolidator: Callable | None = None, limit: int = 20) -> list[dict]:
    """整合所有开启记忆的工作区（cron / 手动触发）。返回每工作区结果。"""
    results: list[dict] = []
    for uuid in _iter_workspace_uuids():
        if not memory_enabled(uuid):
            continue
        try:
            results.append({"workspace_uuid": uuid, **run_consolidation(uuid, consolidator=consolidator, limit=limit)})
        except Exception as e:
            logger.warning("consolidate workspace %s failed: %s", uuid, e)
            results.append({"workspace_uuid": uuid, "error": str(e)})
    return results


_MAINTENANCE_CHECK_SECONDS = 6 * 3600
_maintenance_started = False
_maintenance_guard = threading.Lock()


def schedule_maintenance_check() -> None:
    """启动时 + 每 6 小时检查月度维护是否到期；由共享 lease 决定谁执行。"""
    global _maintenance_started
    with _maintenance_guard:
        if _maintenance_started:
            return
        _maintenance_started = True

    def _loop() -> None:
        while True:
            try:
                from .memory_maintenance import run_if_due
                for uuid in _iter_workspace_uuids():
                    if memory_enabled(uuid):
                        run_if_due(uuid)
            except Exception:
                logger.exception("memory maintenance check failed")
            time.sleep(_MAINTENANCE_CHECK_SECONDS)

    threading.Thread(target=_loop, name="memory-maintenance", daemon=True).start()
