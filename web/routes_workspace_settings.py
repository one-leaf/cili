"""工作区设置路由域（敏感词 / 项目指令与模板）。"""

from __future__ import annotations

import asyncio
import logging
import os
import re
from pathlib import Path

from fastapi import (
    APIRouter,
    Depends,
    HTTPException,
)
from pydantic import BaseModel

from core.paths import project_root
from core.project_instructions import PROJECT_INSTRUCTION_FILES
from web.deps import (
    _get_workspace_info,
    require_workspace_data_dir,
    teen_guard,
)

router = APIRouter()
logger = logging.getLogger(__name__)

class SensitiveWordsRequest(BaseModel):
    enabled: bool = False
    fixed: dict = {}
    rules: list[dict] = []
@router.get("/api/workspaces/{workspace_uuid}/sensitive-words")
async def get_sensitive_words(ws_dir: Path = Depends(require_workspace_data_dir)):
    """读取当前工作区的敏感词替换规则（配置文件 .cili/sensitive_words.json）。"""
    from core.security.sensitive_words import read_config
    return read_config(ws_dir)
@router.put("/api/workspaces/{workspace_uuid}/sensitive-words",
            dependencies=[Depends(teen_guard("config_update"))])
async def save_sensitive_words(request: SensitiveWordsRequest,
                               ws_dir: Path = Depends(require_workspace_data_dir)):
    """保存规则；只影响发给模型的副本，会话与文件保留原文。"""
    from core.security.sensitive_words import write_config
    return write_config(ws_dir, request.model_dump())
_TEMPLATES_DIR = project_root() / "core" / "templates" / "prompts"
# 模板列表展示顺序：先通用 / 角色，再非开发职能，最后技术栈项目模板；未列出的按名称排在末尾
_TEMPLATE_ORDER = (
    "信息学奥赛",
    "后端开发工程师", "前端开发工程师", "全栈开发工程师",
    "架构评审员", "调试工程师", "DevOps工程师", "数据库管理员",
    "技术文档工程师", "代码审查员", "安全审计员", "测试工程师",
    "无障碍审计员", "Web性能审计员", "财务顾问", "金融分析师",
    "销售顾问", "市场营销顾问", "二次元创作助手",
    "Python项目", "FastAPI项目", "TypeScript项目", "React项目",
    "Nextjs项目", "Go项目", "Rust项目",
)
class SaveInstructionsRequest(BaseModel):
    filename: str  # 文件名（AGENTS.md / CLAUDE.md 等）
    content: str
@router.get("/api/workspaces/{workspace_uuid}/instructions")
async def get_instructions(workspace_uuid: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """读取工作区的项目指令文件（AGENTS.md / CLAUDE.md）。

    按优先级查找，返回第一个找到的文件内容和文件名。
    """
    info = _get_workspace_info(workspace_uuid)
    if not info:
        raise HTTPException(status_code=404, detail="Workspace not found")
    workspace_dir = info.get("directory", "")
    if not workspace_dir:
        raise HTTPException(status_code=400, detail="Workspace directory not set")

    for filename in PROJECT_INSTRUCTION_FILES:
        filepath = os.path.join(workspace_dir, filename)
        if os.path.isfile(filepath):
            try:
                content = await asyncio.to_thread(
                    Path(filepath).read_text, encoding="utf-8"
                )
                return {"filename": filename, "content": content, "found": True}
            except Exception as e:
                logger.warning(f"Failed to read {filepath}: {e}")
                continue

    # 未找到任何文件，返回空内容（默认用 AGENTS.md）
    return {"filename": "AGENTS.md", "content": "", "found": False}
@router.put("/api/workspaces/{workspace_uuid}/instructions",
            dependencies=[Depends(teen_guard("config_update"))])
async def save_instructions(workspace_uuid: str, request: SaveInstructionsRequest, ws_dir: Path = Depends(require_workspace_data_dir)):
    """保存项目指令文件到工作区。

    保持原文件名，若指定新文件名则写入对应文件。
    """
    info = _get_workspace_info(workspace_uuid)
    if not info:
        raise HTTPException(status_code=404, detail="Workspace not found")
    workspace_dir = info.get("directory", "")
    if not workspace_dir:
        raise HTTPException(status_code=400, detail="Workspace directory not set")

    # 验证文件名（只允许已知指令文件名）
    filename = request.filename
    # 先拒绝路径成分：白名单/后缀校验挡不住 "../../x.md" 或 "C:/x.md" 逃出工作区
    if (
        not filename
        or filename != os.path.basename(filename)
        or filename in (".", "..")
        or "/" in filename
        or "\\" in filename
    ):
        raise HTTPException(status_code=400, detail=f"Invalid filename: {filename}")
    if filename not in PROJECT_INSTRUCTION_FILES and not filename.endswith(".md"):
        raise HTTPException(status_code=400, detail=f"Invalid filename: {filename}")

    filepath = os.path.join(workspace_dir, filename)
    # 纵深防御：解析后仍须落在工作区内（防符号链接等）
    if not Path(filepath).resolve().is_relative_to(Path(workspace_dir).resolve()):
        raise HTTPException(status_code=400, detail=f"Invalid filename: {filename}")
    try:
        await asyncio.to_thread(
            Path(filepath).write_text, request.content, encoding="utf-8"
        )
        return {"success": True, "filename": filename}
    except Exception as e:
        logger.error(f"Failed to save instructions: {e}")
        raise HTTPException(status_code=500, detail=f"Failed to save: {e}")
class RebuildInstructionsRequest(BaseModel):
    mode: str = "auto"          # auto | create | refresh
    apply: bool = True          # False 时只返回预览
@router.post("/api/workspaces/{workspace_uuid}/instructions/rebuild",
             dependencies=[Depends(teen_guard("config_update"))])
async def rebuild_instructions(
    workspace_uuid: str,
    request: RebuildInstructionsRequest | None = None,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """按当前项目重建项目指令文件（纯规则，不启会话、不调模型）。"""
    info = _get_workspace_info(workspace_uuid)
    if not info:
        raise HTTPException(status_code=404, detail="Workspace not found")
    workspace_dir = info.get("directory", "")
    if not workspace_dir:
        raise HTTPException(status_code=400, detail="Workspace directory not set")

    from core.project_instructions import rebuild

    body = request or RebuildInstructionsRequest()
    if body.mode not in ("auto", "create", "refresh"):
        raise HTTPException(status_code=400, detail=f"Invalid mode: {body.mode}")
    return await asyncio.to_thread(
        rebuild, workspace_dir, workspace_uuid, mode=body.mode, apply=body.apply,
    )
@router.get("/api/workspaces/{workspace_uuid}/instructions/templates")
async def list_instruction_templates(workspace_uuid: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """列出可用的项目指令模板。

    模板存放在 core/templates/prompts/ 目录，为 .md 文件。
    """
    templates = []
    if _TEMPLATES_DIR.exists():
        rank = {name: i for i, name in enumerate(_TEMPLATE_ORDER)}
        files = await asyncio.to_thread(lambda: sorted(
            (f for f in _TEMPLATES_DIR.iterdir() if f.is_file() and f.suffix == ".md"),
            key=lambda f: (rank.get(f.stem, len(rank)), f.stem),
        ))
        for f in files:
            templates.append({
                "name": f.stem,
                "filename": f.name,
            })
    return {"templates": templates}
@router.get("/api/workspaces/{workspace_uuid}/instructions/templates/{template_name}")
async def load_instruction_template(workspace_uuid: str, template_name: str, ws_dir: Path = Depends(require_workspace_data_dir)):
    """加载指定模板的内容。"""
    # 安全检查：防止路径穿越，支持中文文件名
    # 只允许字母、数字、中文、下划线、连字符
    if not re.match(r'^[\w-]+$', template_name):
        raise HTTPException(status_code=400, detail="Invalid template name")

    template_file = _TEMPLATES_DIR / f"{template_name}.md"
    if not template_file.exists():
        raise HTTPException(status_code=404, detail="Template not found")

    try:
        content = await asyncio.to_thread(template_file.read_text, encoding="utf-8")
        return {"name": template_name, "content": content}
    except Exception as e:
        logger.error(f"Failed to read template: {e}")
        raise HTTPException(status_code=500, detail="Failed to read template")

