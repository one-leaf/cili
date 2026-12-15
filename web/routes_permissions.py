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
import os
from pathlib import Path
from types import SimpleNamespace

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core.config import load_global_config
from core.permission_settings import PRESET_META, PRESETS, PermissionConfig
from core.security.permission_rules import PermissionRules, new_rule_id
from core.security.workspace_permission import (
    describe_workspace_permission,
    load_workspace_doc,
    normalize_policy,
    save_workspace_doc,
)
from core.time_utils import now_str
from core.ws.workspaces import get_workspace_cwd, get_workspace_data_dir
from web.deps import (
    reload_all_runners,
    require_workspace_data_dir,
    teen_guard,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_SYSTEM_UUID = "system"

# 简化表单对象 → (tool, kind, 默认匹配方式)
_SIMPLE_TARGETS: dict[str, tuple[str, str, str]] = {
    "command": ("*", "command", "exact"),
    "path:read": ("*", "path:read", "exact"),
    "path:write": ("*", "path:write", "exact"),
    "path:delete": ("*", "path:delete", "exact"),
    "url": ("browser", "browser:navigate", "prefix"),
}


class PermissionSaveRequest(BaseModel):
    preset: str
    policy: dict | None = None
    additional_directories: list[str] | None = None


class RuleCreateRequest(BaseModel):
    decision: str = "allow"
    note: str = ""
    enabled: bool = True
    # 简化表单：target/value（prefix 勾选或路径含通配符时自动推导匹配方式）
    target: str | None = None
    value: str | None = None
    prefix: bool = False
    # 显式字段（高级 / 兼容）
    tool: str | None = None
    kind: str | None = None
    match: dict | None = None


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


def _resolve_rule_request(body: RuleCreateRequest, workspace_uuid: str) -> dict:
    """简化字段或显式字段 → 完整规则字典。"""
    if body.match is not None or body.kind is not None:
        if body.match is None:
            raise HTTPException(status_code=400, detail="缺少规则匹配内容（match）")
        kind = body.kind or "command"
        return {
            "decision": body.decision,
            "tool": body.tool or ("browser" if kind == "browser:navigate" else "*"),
            "kind": kind,
            "match": body.match,
            "note": body.note,
            "enabled": bool(body.enabled),
        }

    target = (body.target or "").strip()
    value = (body.value or "").strip()
    if target not in _SIMPLE_TARGETS or not value:
        raise HTTPException(status_code=400, detail="缺少规则内容（target / value）")
    tool, kind, default_match_type = _SIMPLE_TARGETS[target]
    if kind.startswith("path:"):
        # 相对路径按工作区根目录解析为绝对路径（规则校验要求绝对路径）
        if not os.path.isabs(value):
            value = os.path.normpath(os.path.join(get_workspace_cwd(workspace_uuid), value))
        match_type = "glob" if "*" in value else ("prefix" if body.prefix else "exact")
    elif kind == "command":
        match_type = "prefix" if body.prefix else "exact"
    else:
        match_type = default_match_type
    return {
        "decision": body.decision,
        "tool": tool,
        "kind": kind,
        "match": {"type": match_type, "value": value},
        "note": body.note,
        "enabled": bool(body.enabled),
    }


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
        "builtin_rules": PermissionRules.builtin_rules() if decision in ("all", "deny") else [],
    }


@router.post("/api/workspaces/{workspace_uuid}/permission/rules",
             dependencies=[Depends(teen_guard("config_update"))])
async def create_permission_rule(
    workspace_uuid: str,
    request: Request,
    body: RuleCreateRequest | None = None,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    if body is None:
        raise HTTPException(status_code=400, detail="缺少规则内容")
    payload = _resolve_rule_request(body, workspace_uuid)
    rule = {
        "id": new_rule_id(),
        "enabled": payload["enabled"],
        "decision": payload["decision"],
        "source": "user",
        "tool": payload["tool"],
        "kind": payload["kind"],
        "match": payload["match"],
        "note": payload["note"],
        "created_at": now_str(),
        "hits": 0,
        "last_used_at": "",
    }
    saved = _rules_store(workspace_uuid).add_rule(rule)
    if saved is None:
        raise HTTPException(status_code=400, detail="规则不合法（检查 decision/kind/match）")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "rule": saved}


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


@router.post("/api/workspaces/{workspace_uuid}/permission/rules/revoke-ai",
             dependencies=[Depends(teen_guard("config_update"))])
async def revoke_ai_rules(
    workspace_uuid: str,
    request: Request,
    ws_dir: Path = Depends(require_workspace_data_dir),
):
    _reject_system(workspace_uuid)
    removed = _rules_store(workspace_uuid).revoke_judge_rules()
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "removed": removed}
