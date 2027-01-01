"""Workspace 路由域（工作区 CRUD / 迁移 / 注销）。"""

from __future__ import annotations

import asyncio
import logging
import os

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from pydantic import BaseModel

from core.paths import sessions_dir_for_data_dir
from core.teen.teen_mode import get_teen_mode
from core.time_utils import now_str
from core.ws.workspace_relocation import (
    MigrationError,
    cancel_workspace_migration,
    get_migration_status,
    start_workspace_migration,
)
from core.ws.workspace_relocation import (
    preflight_workspace_migration as preflight_workspace_relocation,
)
from core.ws.workspaces import (
    find_workspace_entry,
    get_workspace_data_dir,
    get_workspace_meta,
    remove_workspace_entry,
    save_workspace_meta,
    validate_workspace_name,
    workspaces_root,
)
from web.deps import (
    _list_all_workspaces,
    _new_short_id,
    _sessions_lock,
    registry,
    teen_guard,
    validate_workspace_uuid,
)

router = APIRouter()
logger = logging.getLogger(__name__)

class CreateWorkspaceRequest(BaseModel):
    name: str
    directory: str = ""
class UpdateWorkspaceRequest(BaseModel):
    name: str | None = None
    directory: str | None = None
class WorkspaceMigrationRequest(BaseModel):
    target_path: str
@router.get("/api/workspaces")
async def list_workspaces():
    """List all workspaces.

    青少年模式：受限工作区带 ``locked: true``，且不返回目录路径
    （避免暴露家长的文件组织）。
    """
    tm = get_teen_mode()
    workspaces = []
    for ws in _list_all_workspaces():
        entry = dict(ws)
        locked = tm.workspace_access(entry.get("uuid", "")) == "locked"
        entry["locked"] = locked
        if locked:
            entry["directory"] = ""
        workspaces.append(entry)
    return {"workspaces": workspaces}
@router.post("/api/workspaces",
             dependencies=[Depends(teen_guard("config_update"))])
async def create_workspace(request: CreateWorkspaceRequest):
    """Create a new workspace.

    Args:
        name: Display name for the workspace
        directory: Working directory path (optional, defaults to the configured workspaces root)
    """
    # Validate name
    err = validate_workspace_name(request.name)
    if err:
        raise HTTPException(status_code=400, detail=err)

    # Generate UUID for data directory
    workspace_uuid = _new_short_id()

    # Default directory: use workspace/ subdir if not specified
    if request.directory:
        workspace_dir = os.path.abspath(request.directory)
    else:
        workspace_dir = str(workspaces_root() / request.name)

    # Create working directory
    os.makedirs(workspace_dir, exist_ok=True)

    # Save workspace config (only metadata, no model config)
    now = now_str()
    ws_config = {
        "workspace_name": request.name,
        "directory": workspace_dir,
        "created_at": now,
        "updated_at": now,
        # 新建工作区默认开启版本管理与记忆
        "git_enabled": True,
        "memory_enabled": True,
    }

    save_workspace_meta(workspace_uuid, ws_config)

    # Create .cili data directory (workspace-local, mirrors directory in index)
    ws_data_dir = get_workspace_data_dir(workspace_uuid)
    ws_data_dir.mkdir(parents=True, exist_ok=True)
    from core.ws.layout_migration import write_layout_marker
    write_layout_marker(ws_data_dir)
    (ws_data_dir / "config" / "approval_rules").mkdir(parents=True, exist_ok=True)
    (ws_data_dir / "config" / "sensitive_words" / "rules").mkdir(parents=True, exist_ok=True)

    # Create sessions directory
    sessions_dir = sessions_dir_for_data_dir(ws_data_dir)
    sessions_dir.mkdir(exist_ok=True)

    # 默认开启版本管理：立即初始化 Git 仓库（子进程阻塞，放线程执行；
    # 失败不阻断创建——首个回合结束的自动提交会再次尝试）
    try:
        from core.ws.workspace_git import init_workspace_git, is_git_initialized
        if not await asyncio.to_thread(is_git_initialized, workspace_uuid):
            ok, msg = await asyncio.to_thread(init_workspace_git, workspace_uuid)
            if not ok:
                logger.warning(f"Workspace created, git init failed: {workspace_uuid}: {msg}")
    except Exception as e:
        logger.warning(f"Workspace created, git init errored: {workspace_uuid}: {e}")

    return {
        "uuid": workspace_uuid,
        "name": request.name,
        "directory": workspace_dir,
    }
def _cleanup_runners_for_workspace(workspace_uuid: str) -> None:
    """Remove runners belonging to the given workspace from the registry.

    Must be called under _sessions_lock.
    """
    registry.remove_workspace(workspace_uuid)
@router.put("/api/workspaces/{workspace_uuid}",
            dependencies=[Depends(teen_guard("config_update"))])
async def update_workspace(workspace_uuid: str, request: UpdateWorkspaceRequest):
    """Update workspace name and/or directory."""
    validate_workspace_uuid(workspace_uuid)
    if workspace_uuid == "system":
        raise HTTPException(status_code=403, detail="System workspace cannot be modified")
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")

    # Load existing config
    config = get_workspace_meta(workspace_uuid)
    if not config:
        raise HTTPException(status_code=404, detail="Workspace config not found")

    # Update name if provided
    if request.name is not None:
        err = validate_workspace_name(request.name)
        if err:
            raise HTTPException(status_code=400, detail=err)
        config["workspace_name"] = request.name

    # 目录变更必须走「数据迁移」：直接改索引会把数据留在旧目录
    if request.directory is not None and request.directory.strip():
        new_dir = os.path.normcase(os.path.abspath(request.directory))
        current_dir = os.path.normcase(os.path.abspath(str(config.get("directory") or "")))
        if new_dir != current_dir:
            raise HTTPException(
                status_code=400,
                detail="移动工作区目录请使用「数据迁移」功能",
            )

    config["updated_at"] = now_str()

    if not save_workspace_meta(workspace_uuid, config):
        raise HTTPException(status_code=500, detail="Failed to save config")

    return {"success": True, "workspace": config}
@router.post("/api/workspaces/{workspace_uuid}/migration/preflight",
             dependencies=[Depends(teen_guard("config_update"))])
async def workspace_migration_preflight(workspace_uuid: str,
                                        request: WorkspaceMigrationRequest):
    """只读预检：目标合法性、体积、文件数、同/跨卷与可用空间。"""
    validate_workspace_uuid(workspace_uuid)
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    try:
        return await asyncio.to_thread(
            preflight_workspace_relocation, workspace_uuid, request.target_path
        )
    except MigrationError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
@router.post("/api/workspaces/{workspace_uuid}/migration",
             dependencies=[Depends(teen_guard("config_update"))])
async def workspace_migration_start(workspace_uuid: str,
                                    request: WorkspaceMigrationRequest):
    """启动后台迁移；立即返回迁移 ID 与预检结果。"""
    validate_workspace_uuid(workspace_uuid)
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    try:
        return await asyncio.to_thread(
            start_workspace_migration, workspace_uuid, request.target_path
        )
    except MigrationError as e:
        raise HTTPException(status_code=e.status_code, detail=str(e))
@router.get("/api/workspaces/{workspace_uuid}/migration")
async def workspace_migration_status(workspace_uuid: str):
    """当前/最近一次迁移状态。"""
    validate_workspace_uuid(workspace_uuid)
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    return get_migration_status(workspace_uuid)
@router.delete("/api/workspaces/{workspace_uuid}/migration",
               dependencies=[Depends(teen_guard("config_update"))])
async def workspace_migration_cancel(workspace_uuid: str):
    """取消迁移（仅复制/校验阶段）。"""
    validate_workspace_uuid(workspace_uuid)
    get_teen_mode().guard_workspace(workspace_uuid, source="web")
    if not cancel_workspace_migration(workspace_uuid):
        raise HTTPException(status_code=409, detail="当前阶段不可取消")
    return {"success": True}
@router.delete("/api/workspaces/{workspace_uuid}",
               dependencies=[Depends(teen_guard("workspace_unregister", hard=True))])
async def unregister_workspace(workspace_uuid: str):
    """从索引注销工作区（保留 .cili 数据目录与工作区文件）。"""
    validate_workspace_uuid(workspace_uuid)
    if workspace_uuid == "system":
        raise HTTPException(status_code=403, detail="System workspace cannot be modified")
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")
    if (get_workspace_meta(workspace_uuid) or {}).get("org_managed"):
        raise HTTPException(
            status_code=403,
            detail="组织托管工作区不能在本地注销，请先在设置中退出组织",
        )
    def _cleanup() -> None:
        with _sessions_lock:
            _cleanup_runners_for_workspace(workspace_uuid)

    await asyncio.to_thread(_cleanup)
    remove_workspace_entry(workspace_uuid)
    logger.info(f"Workspace config removed: {workspace_uuid} (data and files kept)")
    return {"success": True}
