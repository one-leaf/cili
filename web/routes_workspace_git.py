"""Workspace Git 路由域（设置 / 状态 / pull / push）。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import (
    APIRouter,
    HTTPException,
)
from pydantic import BaseModel

from core.ws.workspaces import (
    find_workspace_entry,
    get_workspace_meta,
    save_workspace_meta,
)
from web.deps import validate_workspace_uuid

router = APIRouter()
logger = logging.getLogger(__name__)

class GitSettingsRequest(BaseModel):
    git_enabled: bool
    git_remote_url: str | None = None
    git_username: str | None = None
    git_token: str | None = None
@router.put("/api/workspaces/{workspace_uuid}/git/settings")
async def update_git_settings(workspace_uuid: str, request: GitSettingsRequest):
    """更新工作区 Git 版本管理设置（开关 + 远程仓库）。"""
    validate_workspace_uuid(workspace_uuid)
    if workspace_uuid == "system":
        raise HTTPException(status_code=403, detail="System workspace cannot be modified")
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")
    if (get_workspace_meta(workspace_uuid) or {}).get("org_managed"):
        raise HTTPException(
            status_code=403,
            detail="组织托管工作区的 Git 设置由组织统一管理",
        )

    config = get_workspace_meta(workspace_uuid)
    config["git_enabled"] = request.git_enabled
    if not save_workspace_meta(workspace_uuid, config):
        raise HTTPException(status_code=500, detail="Failed to save config")

    # 如果启用且未初始化，自动初始化 Git 仓库；已有仓库补齐 .gitignore
    init_result = None
    if request.git_enabled:
        from core.ws.workspace_git import (
            ensure_workspace_gitignore,
            init_workspace_git,
            is_git_initialized,
        )
        if not await asyncio.to_thread(is_git_initialized, workspace_uuid):
            ok, msg = await asyncio.to_thread(init_workspace_git, workspace_uuid)
            init_result = {"success": ok, "message": msg}
        else:
            await asyncio.to_thread(ensure_workspace_gitignore, workspace_uuid)

    # 设置远程仓库（三个字段任一变化则更新）
    remote_result = None
    if request.git_remote_url is not None or request.git_username is not None or request.git_token is not None:
        from core.ws.workspace_git import get_git_remote_info, set_git_remote
        remote_url = request.git_remote_url or ""
        username = request.git_username or ""
        token = request.git_token or ""
        ok, msg = await asyncio.to_thread(
            set_git_remote, workspace_uuid, remote_url, username, token
        )
        remote_result = {"success": ok, "message": msg}
        if ok:
            remote_result["remote_info"] = await asyncio.to_thread(
                get_git_remote_info, workspace_uuid
            )

    logger.info(f"Git settings updated: {workspace_uuid} enabled={request.git_enabled}")
    return {
        "success": True,
        "git_enabled": request.git_enabled,
        "init_result": init_result,
        "remote_result": remote_result,
    }
@router.get("/api/workspaces/{workspace_uuid}/git/status")
async def get_git_status(workspace_uuid: str):
    """获取工作区 Git 状态（含远程仓库信息）。"""
    validate_workspace_uuid(workspace_uuid)
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")

    from core.ws.workspace_git import (
        get_git_remote_info,
        get_workspace_git_status,
    )
    status = await asyncio.to_thread(get_workspace_git_status, workspace_uuid)
    status["remote_info"] = await asyncio.to_thread(get_git_remote_info, workspace_uuid)
    return status
@router.post("/api/workspaces/{workspace_uuid}/git/pull")
async def git_pull(workspace_uuid: str):
    """从远程拉取变更。"""
    validate_workspace_uuid(workspace_uuid)
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")

    from core.ws.workspace_git import git_pull as do_pull
    ok, msg = await asyncio.to_thread(do_pull, workspace_uuid)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"success": True, "message": msg}
@router.post("/api/workspaces/{workspace_uuid}/git/push")
async def git_push(workspace_uuid: str):
    """推送到远程仓库。"""
    validate_workspace_uuid(workspace_uuid)
    if not find_workspace_entry(workspace_uuid):
        raise HTTPException(status_code=404, detail="Workspace not found")

    from core.ws.workspace_git import git_push as do_push
    ok, msg = await asyncio.to_thread(do_push, workspace_uuid)
    if not ok:
        raise HTTPException(status_code=400, detail=msg)
    return {"success": True, "message": msg}

