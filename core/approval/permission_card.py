"""审批载荷 / 选项 / 展示意图构造（旧合成卡与新权限运行时共用）。"""

from __future__ import annotations

import time
from typing import Any

from core.approval.approval_labels import (
    ABORT_LABEL,
    APPROVE_LABEL,
    REJECT_LABEL,
    REMEMBER_LABEL,
)
from core.approval.permission_text import build_permission_question
from core.time_utils import now_str


def format_window(seconds: int) -> str:
    """把秒数格式化为卡片/提示里的中文时长。"""
    if seconds and seconds % 60 == 0:
        minutes = seconds // 60
        return f"{minutes} 分钟"
    if seconds and seconds > 60:
        return f"{seconds // 60} 分 {seconds % 60} 秒"
    return f"{int(seconds or 0)} 秒"


def build_approval_payload(
    permission: dict,
    approval_cfg,
    *,
    interface: str = "",
    now: float | None = None,
) -> dict[str, Any]:
    """补齐审批载荷的生命周期字段（超时 / 期限 / 自动恢复 / 发卡接口）。"""
    now_ts = time.time() if now is None else float(now)
    timeout = int(getattr(approval_cfg, "timeout_seconds", 300) or 0)
    payload = dict(permission)
    payload.update({
        "timeout_seconds": timeout,
        "deadline_ts": (now_ts + timeout) if timeout > 0 else 0,
        "auto_resume": str(getattr(approval_cfg, "auto_resume", "web") or "web"),
        "interface": interface or "",
        "created_at": now_str(),
    })
    return payload


def build_approval_ask_input(permission: dict, pending_payload: dict) -> dict[str, Any]:
    """构造审批卡（ask_user 形状的 questions + intent），前端按 intent 渲染按钮。"""
    options: list[dict[str, str]] = [
        {"label": APPROVE_LABEL, "description": "批准后本会话内执行相同操作（含委派给子代理）不再询问。"},
    ]
    # 运行时路径无法生成可靠前缀，不能提供“一直允许”，否则会假报成功。
    if permission.get("dynamic_kind") != "opaque" or permission.get("scope_key"):
        options.append({
            "label": REMEMBER_LABEL,
            "description": (
                "本会话内放行该类操作（含其它参数），不写入持久规则。"
                if permission.get("scope_key") else
                "批准并写入此工作区（按展示的规则粒度），重启后仍自动放行同类操作。"
            ),
        })
    options.append({"label": REJECT_LABEL, "description": "拒绝执行该操作，Agent 可以换个方式继续。"})
    options.append({"label": ABORT_LABEL, "description": "终止当前任务，本次回合结束，不再自动继续。"})
    return {
        "questions": [
            {
                "question": build_permission_question(permission),
                "header": "权限确认",
                "options": options,
                # 展示意图：只影响前端渲染与 label → decision 的映射，不改变答案编码
                "intent": {
                    "kind": "approval",
                    "approve": APPROVE_LABEL,
                    "always": REMEMBER_LABEL,
                    # opaque 动作无法生成持久规则：前端据此隐藏「一直允许」
                    "remember": permission.get("dynamic_kind") != "opaque"
                    or bool(permission.get("scope_key")),
                    # 有 scope_key 但无规则类型：卡片说明「本会话放行整类动作」
                    "sessionOnly": bool(permission.get("scope_key")),
                    "reject": REJECT_LABEL,
                    "abort": ABORT_LABEL,
                    # 展示元数据（前端倒计时用）；模型可见但无副作用
                    "deadline_ts": pending_payload.get("deadline_ts", 0),
                    "timeout_seconds": pending_payload.get("timeout_seconds", 0),
                },
            }
        ]
    }


__all__ = [
    "build_approval_ask_input",
    "build_approval_payload",
    "format_window",
]
