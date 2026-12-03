"""Memory 管理（v3 记忆）路由域。"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from pydantic import BaseModel

from core.config import (
    get_workspace_data_dir,
    get_workspace_meta,
    save_workspace_meta,
)
from core.memory_pipeline import run_consolidation
from core.memory_service import memory_enabled
from core.memory_store import Journal, MemoryStore
from core.teen_mode import deny_message, get_teen_mode
from web.deps import _SAFE_ID_RE, csrf_protect, validate_workspace_uuid

router = APIRouter()
logger = logging.getLogger(__name__)


# ---------- Models ----------

class UpdateMemoryEntryRequest(BaseModel):
    """更新记忆条目（title/description/tags/content 均可选）。"""
    title: str | None = None
    description: str | None = None
    tags: list[str] | None = None
    content: str | None = None


class MemorySettingsRequest(BaseModel):
    """记忆功能开关。"""
    memory_enabled: bool


def _memory_dir(workspace_uuid: str) -> Path:
    validate_workspace_uuid(workspace_uuid)
    # 受限工作区守卫（本域不经过 require_workspace_data_dir，这里是全部写端点的咽喉）
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    md = get_workspace_data_dir(workspace_uuid) / "memory"
    if not md.is_dir():
        raise HTTPException(status_code=404, detail="该工作区尚未启用记忆")
    return md


def _validate_memory_name(name: str) -> None:
    if not _SAFE_ID_RE.match(name):
        raise HTTPException(status_code=400, detail="Invalid memory entry name")


@router.get("/api/workspaces/{workspace_uuid}/memory")
async def list_memory(workspace_uuid: str, memory_type: str = "", status: str = "", q: str = ""):
    """记忆总览：统计 + 条目列表（可按 memory_type/status/关键词过滤）+ 待整合数 + 开关。"""
    validate_workspace_uuid(workspace_uuid)
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    md = get_workspace_data_dir(workspace_uuid) / "memory"
    if not md.is_dir():
        return {"enabled": memory_enabled(workspace_uuid),
                "stats": {"total": 0, "archived": 0, "stale": 0,
                          "by_type": {"fact": 0, "preference": 0, "skill": 0, "reference": 0}},
                "entries": [], "pending": 0, "maintenance": {}}
    store = MemoryStore(md)
    try:
        entries = await asyncio.to_thread(
            store.list, type_=memory_type or None, status=status or None
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    if q:
        ql = q.lower()
        entries = [
            e for e in entries
            if ql in str(e.get("name", "")).lower()
            or ql in str(e.get("title", "")).lower()
            or ql in str(e.get("description", "")).lower()
            or ql in str(e.get("tags", [])).lower()
        ]
    journal = Journal(md)
    stats, pending = await asyncio.gather(
        asyncio.to_thread(store.stat),
        asyncio.to_thread(journal.pending_count),
    )
    try:
        from core.memory_maintenance import load_state
        maintenance = load_state(workspace_uuid)
    except Exception:
        maintenance = {}
    return {
        "enabled": memory_enabled(workspace_uuid),
        "stats": stats,
        "entries": entries[:500],
        "pending": pending,
        "maintenance": maintenance,
    }


@router.get("/api/workspaces/{workspace_uuid}/memory/entries/{name}")
async def get_memory_entry(workspace_uuid: str, name: str):
    """查看条目全文（只读，不递增 usage_count）。"""
    _validate_memory_name(name)
    md = _memory_dir(workspace_uuid)
    try:
        fm, body = MemoryStore(md).peek(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"entry": fm, "body": body}


@router.put("/api/workspaces/{workspace_uuid}/memory/entries/{name}")
async def update_memory_entry(workspace_uuid: str, name: str, request: UpdateMemoryEntryRequest, request_raw: Request = None):
    """编辑条目字段。"""
    csrf_protect(request_raw)
    _validate_memory_name(name)
    if all(value is None for value in (
        request.title, request.description, request.tags, request.content,
    )):
        raise HTTPException(status_code=400, detail="没有需要更新的字段")
    md = _memory_dir(workspace_uuid)
    store = MemoryStore(md)
    try:
        store.update(
            name,
            title=request.title,
            description=request.description,
            tags=request.tags,
            content=request.content,
        )
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))
    return {"ok": True}


@router.post("/api/workspaces/{workspace_uuid}/memory/entries/{name}/archive")
async def archive_memory_entry(workspace_uuid: str, name: str, request_raw: Request = None):
    """归档条目（移出索引，不再参与检索）。

    青少年模式 deny_memory_delete：归档移出索引等同隐藏记录，与
    「记录不可抹除」一致，需解锁窗口（§2.4）。
    """
    csrf_protect(request_raw)
    _validate_memory_name(name)
    tm = get_teen_mode()
    if tm.policy().get("deny_memory_delete") and not tm.is_unlocked():
        tm.audit("deny", action="memory_delete", target=name, source="web")
        tm.record_denied("memory_delete")
        raise HTTPException(status_code=403, detail=deny_message("memory_delete"))
    md = _memory_dir(workspace_uuid)
    try:
        MemoryStore(md).archive(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@router.post("/api/workspaces/{workspace_uuid}/memory/entries/{name}/restore")
async def restore_memory_entry(workspace_uuid: str, name: str, request_raw: Request = None):
    """从归档恢复条目。"""
    csrf_protect(request_raw)
    _validate_memory_name(name)
    md = _memory_dir(workspace_uuid)
    try:
        MemoryStore(md).restore(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@router.post("/api/workspaces/{workspace_uuid}/memory/entries/{name}/delete")
async def delete_memory_entry(workspace_uuid: str, name: str, request_raw: Request = None):
    """永久删除条目（不可恢复）。青少年模式 deny_memory_delete 下需解锁。"""
    csrf_protect(request_raw)
    _validate_memory_name(name)
    tm = get_teen_mode()
    if tm.policy().get("deny_memory_delete") and not tm.is_unlocked():
        tm.audit("deny", action="memory_delete", target=name, source="web")
        tm.record_denied("memory_delete")
        raise HTTPException(status_code=403, detail=deny_message("memory_delete"))
    md = _memory_dir(workspace_uuid)
    try:
        MemoryStore(md).delete(name)
    except ValueError as e:
        raise HTTPException(status_code=404, detail=str(e))
    return {"ok": True}


@router.post("/api/workspaces/{workspace_uuid}/memory/consolidate")
async def consolidate_memory(workspace_uuid: str, request_raw: Request = None):
    """手动触发记忆整合（journal → 条目）。"""
    csrf_protect(request_raw)
    _memory_dir(workspace_uuid)
    # 手动整合一次清空待整合队列（每批 limit=20，最多 4 批）
    result = await asyncio.to_thread(run_consolidation, workspace_uuid, max_batches=4)
    return result


@router.put("/api/workspaces/{workspace_uuid}/memory/settings")
async def update_memory_settings(workspace_uuid: str, request: MemorySettingsRequest, request_raw: Request = None):
    """开/关工作区记忆功能（提取钩子 + cron 整合都受此开关控制）。"""
    csrf_protect(request_raw)
    validate_workspace_uuid(workspace_uuid)
    cfg = get_workspace_meta(workspace_uuid)
    if not cfg:
        raise HTTPException(status_code=404, detail="Workspace not found")
    cfg["memory_enabled"] = request.memory_enabled
    save_workspace_meta(workspace_uuid, cfg)
    return {"ok": True, "memory_enabled": request.memory_enabled}
