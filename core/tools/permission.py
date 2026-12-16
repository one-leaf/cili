"""权限模块的兼容门户：文案与决策 id 已下沉 ``core.approval.permission_text``。

``core.security.tool_gate`` 需要这些文案，而它又要用 ``core.tools.result``
的 ``ToolResult`` 载体。文案留在这里会让 ``core.tools`` 的包初始化反过来
拉起 ``tool_gate``，形成导入环——所以纯字符串构造搬到了不依赖 tools/security
的 ``core.approval.permission_text``；本模块只做重导出，保住既有 import 路径。

``build_approved_actions_section`` 依赖会话批准存储与落盘规则（安全层），
留在本模块，仍从 ``core.security`` 取数据。
"""

from __future__ import annotations

from core.approval.permission_text import (
    META_KEY,
    canonicalize_command,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
    permission_decision_id,
    permission_placeholder_text,
    relative_escape_text,
    user_reject_hint,
)
from core.security.permission_state import PermissionStore, append_permission_audit

__all__ = [
    "ABORT_LABEL",
    "APPROVE_LABEL",
    "META_KEY",
    "PermissionStore",
    "REJECT_LABEL",
    "REMEMBER_LABEL",
    "append_permission_audit",
    "build_approved_actions_section",
    "build_permission_question",
    "canonicalize_command",
    "denied_rule_text",
    "judge_deny_text",
    "judge_unavailable_text",
    "no_channel_text",
    "permission_decision_id",
    "permission_placeholder_text",
    "relative_escape_text",
    "user_reject_hint",
]

from core.approval.approval_labels import (  # noqa: E402,F401 —— 重导出：审批按钮文案
    ABORT_LABEL,
    APPROVE_LABEL,
    REJECT_LABEL,
    REMEMBER_LABEL,
)
from core.approval.permission_text import build_permission_question  # noqa: E402,F401


def build_approved_actions_section(store: "PermissionStore | None", rules=None) -> str:
    """子代理任务消息中下放的已批准动作与已落盘规则段落。"""
    if not store and not rules:
        return ""
    lines: list[str] = []
    if store:
        approved = store.approved_commands()
        navigations = store.approved_navigations()
        path_rules = store.approved_path_rules()
        if approved or navigations or path_rules:
            lines += ["### Session-approved actions", ""]
            if approved:
                lines.append("The following commands have been approved by the user for this session:")
                lines += [f"- `{cmd}`" for cmd in approved]
            if navigations:
                lines.append("The following navigation URLs have been approved for this session:")
                lines += [f"- navigate `{url}`" for url in navigations]
            if path_rules:
                lines.append("The following file operations have been approved for this session:")
                for rule in path_rules:
                    verb = {"path:read": "read", "path:delete": "delete"}.get(rule["kind"], "write")
                    lines.append(f"- {verb} `{rule['command']}`")
            lines.append("")
    if rules:
        displays = rules.granted_displays()
        if displays:
            lines += [
                "### Workspace-approved rules",
                "",
                "The following rules were approved (by the user or the safety judge) in this",
                "workspace and take effect permanently:",
            ]
            lines += [f"- {d}" for d in displays]
            lines.append("")
    return "\n".join(lines) if lines else ""
