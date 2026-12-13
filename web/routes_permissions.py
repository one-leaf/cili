"""权限配置与规则管理 API。

- 配置读写 ``setting.json`` 顶层 ``permissions`` 字段（不放进 system）；
- 规则 CRUD 读写全局/工作区 ``approval_rules.json``（decision=allow/deny/ask）；
- 变更后刷新缓存 runner，下一动作生效。
"""

from __future__ import annotations

import asyncio
import logging

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel

from core.config import load_global_config, save_global_config
from core.paths import data_dir
from core.permission_settings import PermissionConfig
from core.security.permission_rules import PermissionRules, new_rule_id
from core.time_utils import now_str
from core.workspaces import get_workspace_data_dir, load_workspaces_index
from web.deps import (
    csrf_protect,
    reload_all_runners,
    require_workspace_data_dir,
    teen_guard,
)

logger = logging.getLogger(__name__)
router = APIRouter()

_DEFAULT_GLOBAL_RULES = data_dir() / "approval_rules.json"


class PermissionUpdateRequest(BaseModel):
    permissions: dict


class RuleCreateRequest(BaseModel):
    decision: str = "allow"
    tool: str = "*"
    kind: str = "command"
    match: dict
    note: str = ""
    enabled: bool = True


class RuleUpdateRequest(BaseModel):
    decision: str | None = None
    tool: str | None = None
    kind: str | None = None
    match: dict | None = None
    note: str | None = None
    enabled: bool | None = None


def _global_rules_path(cfg: PermissionConfig):
    return cfg.global_rules_path or str(_DEFAULT_GLOBAL_RULES)


def _rules_store(scope: str) -> PermissionRules:
    raw = load_global_config()
    cfg = PermissionConfig.from_dict(raw.get("permissions") or {})
    global_path = _global_rules_path(cfg)
    if scope == "global":
        return PermissionRules(None, global_path=global_path, hot_reload=False)
    if scope == "system":
        raise HTTPException(status_code=400, detail="system 工作区不开放权限规则管理")
    require_workspace_data_dir(scope)  # 存在性 + 青少年工作区守卫
    path = get_workspace_data_dir(scope) / "approval_rules.json"
    return PermissionRules(path, global_path=global_path, hot_reload=False)


@router.get("/api/permissions")
async def get_permissions():
    raw = load_global_config()
    cfg = PermissionConfig.from_dict(raw.get("permissions") or {})
    workspaces = [
        {"uuid": entry.get("uuid", ""), "name": entry.get("workspace_name", "")}
        for entry in load_workspaces_index()
        if entry.get("uuid") and entry.get("uuid") != "system"
    ]
    return {
        "permissions": cfg.to_dict(),
        "builtin_rules": PermissionRules.builtin_rules(),
        "readonly_groups": {k: list(v) for k, v in PermissionRules.readonly_groups().items()},
        "workspaces": workspaces,
        "rules_scopes": ["global"] + [w["uuid"] for w in workspaces],
    }


@router.get("/api/permissions/judge-stats")
async def judge_stats():
    """当前活跃 runner 的判定器计数（进程内，不落盘）。"""
    from web.deps import registry
    with registry.lock:
        runners = list(registry.items())
    totals: dict[str, float] = {}
    sessions = 0
    for _, runner in runners:
        stats = getattr(getattr(runner, "permission_judge", None), "stats", None)
        if not stats:
            continue
        sessions += 1
        for key, value in stats.items():
            if isinstance(value, (int, float)):
                totals[key] = totals.get(key, 0) + value
    return {"sessions": sessions, "totals": totals}


@router.put("/api/permissions",
            dependencies=[Depends(teen_guard("config_update"))])
async def update_permissions(request: Request, body: PermissionUpdateRequest):
    csrf_protect(request)
    cfg = PermissionConfig.from_dict(body.permissions or {})
    raw = load_global_config()
    # to_dict() 只输出已知字段；保留迁移标记，避免用户保存一次设置就重启
    # 「allow → ai」的一次性迁移。
    existing = raw.get("permissions") if isinstance(raw.get("permissions"), dict) else {}
    saved = cfg.to_dict()
    if existing.get("_migrated_default_mode") is True:
        saved["_migrated_default_mode"] = True
    raw["permissions"] = saved
    if not save_global_config(raw):
        raise HTTPException(status_code=500, detail="保存权限配置失败")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "permissions": cfg.to_dict()}


@router.get("/api/permissions/rules")
async def list_permission_rules(scope: str = "global", decision: str = "all"):
    store = _rules_store(scope)
    rules = store.all_rules(scope)
    if decision in ("allow", "deny", "ask"):
        rules = [r for r in rules if r.get("decision") == decision]
    return {
        "scope": scope,
        "rules": rules,
        "builtin_rules": PermissionRules.builtin_rules() if decision in ("all", "deny") else [],
    }


@router.post("/api/permissions/rules",
             dependencies=[Depends(teen_guard("config_update"))])
async def create_permission_rule(request: Request, scope: str = "global",
                                 body: RuleCreateRequest | None = None):
    csrf_protect(request)
    if body is None:
        raise HTTPException(status_code=400, detail="缺少规则内容")
    store = _rules_store(scope)
    rule = {
        "id": new_rule_id(),
        "enabled": bool(body.enabled),
        "decision": body.decision,
        "source": "user",
        "tool": body.tool or "*",
        "kind": body.kind,
        "match": body.match,
        "note": body.note,
        "created_at": now_str(),
        "hits": 0,
        "last_used_at": "",
    }
    saved = store.add_rule(rule, scope)
    if saved is None:
        raise HTTPException(status_code=400, detail="规则不合法（检查 decision/kind/match）")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "rule": saved}


@router.patch("/api/permissions/rules/{rule_id}",
              dependencies=[Depends(teen_guard("config_update"))])
async def update_permission_rule(rule_id: str, request: Request,
                                 scope: str = "global",
                                 body: RuleUpdateRequest | None = None):
    csrf_protect(request)
    if body is None:
        raise HTTPException(status_code=400, detail="缺少规则内容")
    updates = body.model_dump(exclude_none=True)
    store = _rules_store(scope)
    saved = store.update_rule(rule_id, updates, scope)
    if saved is None:
        raise HTTPException(status_code=404, detail="规则不存在或不可修改")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "rule": saved}


@router.delete("/api/permissions/rules/{rule_id}",
               dependencies=[Depends(teen_guard("config_update"))])
async def delete_permission_rule(rule_id: str, request: Request, scope: str = "global"):
    csrf_protect(request)
    store = _rules_store(scope)
    if not store.delete_rule(rule_id, scope):
        raise HTTPException(status_code=404, detail="规则不存在或不可删除")
    await asyncio.to_thread(reload_all_runners)
    return {"success": True}


@router.post("/api/permissions/rules/revoke-ai",
             dependencies=[Depends(teen_guard("config_update"))])
async def revoke_ai_rules(request: Request, scope: str = "global"):
    csrf_protect(request)
    store = _rules_store(scope)
    removed = store.revoke_judge_rules(scope)
    await asyncio.to_thread(reload_all_runners)
    return {"success": True, "removed": removed}
