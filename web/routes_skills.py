"""技能管理路由域：浏览、添加（地址直装）、删除。"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core import skill_store, skills_catalog
from core.skill_store import SkillInstallError
from core.teen_mode import get_teen_mode
from web.deps import csrf_protect, teen_guard, validate_workspace_uuid

router = APIRouter()
logger = logging.getLogger(__name__)


class PreviewRequest(BaseModel):
    """解析技能地址（只下载与预览，不落位）。"""

    workspace: str = ""
    address: str


class InstallRequest(BaseModel):
    """把 preview 选中的候选安装到工作区。"""

    workspace: str = ""
    token: str
    select: str = ""
    id: str | None = None
    overwrite: bool = False


def _check_workspace(workspace: str) -> str:
    if workspace:
        validate_workspace_uuid(workspace)
        get_teen_mode().guard_workspace(workspace, source="web")
    return workspace


def _http_error(exc: SkillInstallError) -> HTTPException:
    return HTTPException(
        status_code=exc.status,
        detail={"code": exc.code, "message": exc.message},
    )


@router.get("/api/skills")
async def list_skills(workspace: str = ""):
    """当前工作区可见的全部技能（工作区 + 内置，不做角色过滤）。"""
    _check_workspace(workspace)
    skills = await asyncio.to_thread(skills_catalog.list_all_skills, workspace)
    return {"skills": skills}


@router.get("/api/skills/{skill_id}")
async def get_skill(skill_id: str, workspace: str = ""):
    """技能详情：原始 skill.md + 文件清单。"""
    _check_workspace(workspace)
    entry = await asyncio.to_thread(skills_catalog.get_skill, skill_id, workspace)
    if entry is None:
        raise HTTPException(status_code=404, detail="技能不存在")
    files = await asyncio.to_thread(skills_catalog.list_skill_files, entry["dir"])
    meta = entry["meta"]
    return {
        "id": entry["id"],
        "name": meta.get("name", entry["id"]),
        "description": meta.get("description", ""),
        "roles": skills_catalog._as_frontmatter_list(meta.get("roles")) if meta.get("roles") else [],
        "interfaces": (
            skills_catalog._as_frontmatter_list(meta.get("interfaces"))
            if meta.get("interfaces") else []
        ),
        "source": entry["source"],
        "content": entry["content"],
        "files": files,
    }


@router.post("/api/skills/preview", dependencies=[Depends(teen_guard("skill_install"))])
async def preview_skill(req: PreviewRequest, request: Request):
    """下载并解析地址，返回 staging token 与候选技能。"""
    csrf_protect(request)
    _check_workspace(req.workspace)
    try:
        return await asyncio.to_thread(skill_store.preview, req.workspace, req.address)
    except SkillInstallError as e:
        raise _http_error(e)


@router.post("/api/skills/install", dependencies=[Depends(teen_guard("skill_install"))])
async def install_skill(req: InstallRequest, request: Request):
    """安装 preview 选中的候选技能。"""
    csrf_protect(request)
    _check_workspace(req.workspace)
    try:
        return await asyncio.to_thread(
            skill_store.install,
            req.workspace,
            req.token,
            req.select,
            req.id or None,
            req.overwrite,
        )
    except SkillInstallError as e:
        raise _http_error(e)


@router.delete("/api/skills/{skill_id}", dependencies=[Depends(teen_guard("skill_delete"))])
async def delete_skill(skill_id: str, request: Request, workspace: str = ""):
    """删除工作区技能（内置只读）。"""
    csrf_protect(request)
    _check_workspace(workspace)
    try:
        await asyncio.to_thread(skill_store.delete, workspace, skill_id)
    except SkillInstallError as e:
        raise _http_error(e)
    return {"deleted": True, "id": skill_id}
