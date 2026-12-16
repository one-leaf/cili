"""工作区权限配置与规则管理 API。

- 配置读写 ``{workspace}/.cili/config/permission.json``（预设 / custom policy /
  additional_directories）；
- 规则 CRUD 读写工作区 ``{workspace}/.cili/approval_rules.json``（解析到
  ``config/approval_rules/``，decision=allow/deny/ask）；
- 变更后刷新缓存 runner，下一动作生效。
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core.approval.permission_settings import PRESET_META, PRESETS, PermissionConfig
from core.config import load_global_config
from core.security.permission_rules import PermissionRules
from core.security.workspace_permission import (
    describe_workspace_permission,
    load_workspace_doc,
    normalize_policy,
    save_workspace_doc,
)
from core.ws.workspaces import get_workspace_cwd, get_workspace_data_dir
from web.deps import (
    reload_all_runners,
    require_workspace_data_dir,
    teen_guard,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_SYSTEM_UUID = "system"


class PermissionSaveRequest(BaseModel):
    preset: str
    policy: dict | None = None
    additional_directories: list[str] | None = None


class RuleUpdateRequest(BaseModel):
    decision: str | None = None
    tool: str | None = None
    kind: str | None = None
    match: dict | None = None
    note: str | None = None
    enabled: bool | None = None


def _runtime_config() -> SimpleNamespace:
    raw = load_global_config()
    return SimpleNamespace(
        permissions=PermissionConfig.from_dict(raw.get("permissions") or {})
    )


def _reject_system(workspace_uuid: str) -> None:
    if workspace_uuid == _SYSTEM_UUID:
        raise HTTPException(status_code=400, detail="system 工作区不开放权限规则管理")


def _rules_store(workspace_uuid: str) -> PermissionRules:
    return PermissionRules(
        get_workspace_data_dir(workspace_uuid) / "approval_rules.json",
        workspace_root=get_workspace_cwd(workspace_uuid),
        hot_reload=False,
    )


@router.get("/api/workspaces/{workspace_uuid}/permission")
async def get_workspace_permission(
    workspace_uuid: str,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """当前工作区权限配置：预设/策略/额外目录 + 预设目录 + 只读分组。"""
    data = describe_workspace_permission(_runtime_config(), workspace_uuid)
    return {
        "workspace": workspace_uuid,
        **data,
        "presets": [
            {**item, "policy": normalize_policy(PRESETS[item["name"]])}
            for item in PRESET_META
        ],
        "readonly_groups": {
            k: list(v) for k, v in PermissionRules.readonly_groups().items()
        },
    }


@router.put("/api/workspaces/{workspace_uuid}/permission",
            dependencies=[Depends(teen_guard("config_update"))])
async def update_workspace_permission(
    workspace_uuid: str,
    request: Request,
    body: PermissionSaveRequest,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    """保存当前工作区权限配置（预设或 custom policy）。"""
    _reject_system(workspace_uuid)
    existing = load_workspace_doc(workspace_uuid) or {}
    dirs = (
        body.additional_directories
        if body.additional_directories is not None
        else existing.get("additional_directories", [])
    )
    doc: dict = {"preset": body.preset, "additional_directories": list(dirs or [])}
    if body.preset == "custom":
        if body.policy is None:
            raise HTTPException(status_code=400, detail="自定义预设需要提供 policy")
        doc["policy"] = body.policy
    try:
        saved = save_workspace_doc(workspace_uuid, doc)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    await asyncio.to_thread(reload_all_runners)
    data = describe_workspace_permission(_runtime_config(), workspace_uuid)
    return {"success": True, "saved": saved, **data}


@router.get("/api/workspaces/{workspace_uuid}/permission/rules")
async def list_permission_rules(
    workspace_uuid: str,
    decision: str = "all",
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    rules = _rules_store(workspace_uuid).all_rules()
    if decision in ("allow", "deny", "ask"):
        rules = [r for r in rules if r.get("decision") == decision]
    return {
        "workspace": workspace_uuid,
        "rules": rules,
        "builtin_rules": PermissionRules.builtin_rules(),
    }


@router.patch("/api/workspaces/{workspace_uuid}/permission/rules/{rule_id}",
              dependencies=[Depends(teen_guard("config_update"))])
async def update_permission_rule(
    workspace_uuid: str,
    rule_id: str,
    request: Request,
    body: RuleUpdateRequest | None = None,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    if body is None:
        raise HTTPException(status_code=400, detail="缺少规则内容")
    updates = body.model_dump(exclude_none=True)
    saved = _rules_store(workspace_uuid).update_rule(rule_id, updates)
    if saved is None:
        raise HTTPException(status_code=404, detail="规则不存在或不可修改")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "rule": saved}


@router.delete("/api/workspaces/{workspace_uuid}/permission/rules/{rule_id}",
               dependencies=[Depends(teen_guard("config_update"))])
async def delete_permission_rule(
    workspace_uuid: str,
    rule_id: str,
    request: Request,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    if not _rules_store(workspace_uuid).delete_rule(rule_id):
        raise HTTPException(status_code=404, detail="规则不存在或不可删除")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True}


@router.post("/api/workspaces/{workspace_uuid}/permission/rules/clear",
             dependencies=[Depends(teen_guard("config_update"))])
async def clear_permission_rules(
    workspace_uuid: str,
    request: Request,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    removed = _rules_store(workspace_uuid).clear_rules()
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "removed": removed}
