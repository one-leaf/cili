"""权限文案与决策 id（给 LLM / 前端看）。

会话批准存储与审计在 ``core/security/permission_state.py``；规则引擎在
``core/security/permission_rules.py``。本文只放纯字符串构造与稳定哈希，
**不导入 ``core.tools`` 与 ``core.security``**——``tool_gate`` 需要这些文案，
而它又要用 ``core.tools.result`` 的 ``ToolResult`` 载体，文案若留在这里会成环。
"""

from __future__ import annotations

import hashlib
import re
from typing import Any

from .approval_labels import APPROVE_LABEL, REJECT_LABEL, REMEMBER_LABEL

META_KEY = "permission_required"

_RISK_LABELS = {"low": "低", "medium": "中", "high": "高"}


def canonicalize_command(command: str) -> str:
    """生成稳定 decision_id 的规范化文本（转调规则引擎的唯一实现）。

    延迟导入：``permission_rules`` 会反过来用到本模块的同层安全模块，
    顶层导入会让「工具门与规则引擎」重新成环。decision_id 决定已落盘
    allow 规则是否命中，口径必须与规则引擎逐字一致，所以不另抄一份。
    """
    from core.security.permission_rules import canonical_text

    return canonical_text(command)


def permission_decision_id(command: str) -> str:
    return hashlib.sha256(canonicalize_command(command).encode("utf-8")).hexdigest()[:16]


def relative_escape_text(paths: list[str]) -> str:
    """相对路径跳出工作区时的拒绝文案（给 LLM 看）。"""
    shown = "、".join(f"`{p}`" for p in paths[:3])
    more = " 等" if len(paths) > 3 else ""
    return (
        f"Error: 相对路径 {shown}{more} 跳出了工作区边界。\n"
        "工作区内请使用相对路径；如果确实需要访问工作区外文件，请改用绝对路径"
        "（会按权限策略审批），临时产物请放到 `.cili/tmp/`。"
    )


def _risk_label(risk: str) -> str:
    return _RISK_LABELS.get(risk, "中")


def _target_label(kind: str) -> str:
    if kind == "browser:navigate":
        return "地址"
    if kind.startswith("path:"):
        return "路径"
    return "操作"


def _mono(text: str) -> str:
    """含反斜杠的动态文本用代码段包住，避免 Markdown 把 ``\\.`` 渲染成 ``.``。"""
    text = str(text)
    return f"`{text}`" if "\\" in text else text


_SECRET_RE = re.compile(
    r"((?:PASSWORD|PASSWD|PASS|TOKEN|SECRET|API[_\-]?KEY|ACCESS[_\-]?KEY)\s*=\s*)(\S+)",
    re.IGNORECASE,
)


def mask_secrets(text: str) -> str:
    """命令里的口令/令牌值替换成 ``***``（卡片只用于展示，不改审计原文）。"""
    return _SECRET_RE.sub(lambda m: m.group(1) + "***", str(text or ""))


_SEGMENT_SPLIT_RE = re.compile(r"&&|\|\||;|\n")


def _command_brief(command: str, *, limit: int = 60, max_segments: int = 3) -> str:
    """多段命令的分段摘要：每段前 ``limit`` 字符，最多 ``max_segments`` 段。

    只用于卡片展示，按常见分隔符粗切即可——这里不引入词法器（本模块的
    约定是不依赖 ``core.security``，避免 ``tool_gate`` 成环）。
    """
    parts = [mask_secrets(" ".join(s.split())[:limit]) for s in _SEGMENT_SPLIT_RE.split(command)]
    parts = [p for p in parts if p]
    if not parts:
        return ""
    brief = "；".join(parts[:max_segments])
    if len(parts) > max_segments:
        brief += "；…"
    return brief


def approved_rule_preview(permission: dict[str, Any]) -> str:
    """预览「一直允许」将保存的工作区规则粒度（多段命令逐段列出）。

    返回空串表示不适用（opaque / scope_key）或无法生成持久规则。
    """
    kind = str(permission.get("kind") or "command")
    if kind == "mcp" or permission.get("scope_key"):
        return ""
    if str(permission.get("dynamic_kind") or "") == "opaque":
        return ""
    try:
        # 延迟导入：规则引擎会反过来依赖同层安全模块（见模块文档）。
        from core.security.permission_rules import build_granted_rule

        built = build_granted_rule(
            kind=kind,
            tool=str(permission.get("tool") or "*"),
            action=str(permission.get("command") or ""),
            decision="allow",
            suggested=permission.get("suggested_rule"),
            granted_by="user",
            summary=str(permission.get("summary") or ""),
            decision_id=str(permission.get("decision_id") or ""),
        )
    except Exception:  # noqa: BLE001 —— 预览失败不影响卡片本身
        return ""
    displays = [str(r.get("display") or "").strip() for r in built.rules]
    displays = [d for d in displays if d]
    return "；".join(displays)


def build_permission_question(permission: dict[str, Any]) -> str:
    """构造权限确认卡文案（含含义/风险/理由/动态路径说明）。"""
    kind = permission.get("kind", "command")
    summary = str(permission.get("summary") or "").strip()
    risk = str(permission.get("risk") or "").strip()
    reason = str(permission.get("reason") or "").strip()
    display = str(permission.get("display") or permission.get("command") or "").strip()
    dynamic_kind = str(permission.get("dynamic_kind") or "")
    source = str(permission.get("source") or "").strip()

    def _path_verb(default: str) -> str:
        if display.startswith(("读取", "写入", "删除")):
            return display
        return f"{default} {display}".strip()

    shown = mask_secrets(display)
    if kind == "browser:navigate":
        head = f"检测到非公网地址导航，需要您批准后才能执行：\n\n地址：`{shown}`\n"
    elif kind == "path:read":
        head = f"检测到工作区外文件读取，需要您批准后才能执行：\n\n操作：{_mono(_path_verb('读取'))}\n"
    elif kind == "path:delete":
        head = f"检测到工作区外文件操作，需要您批准后才能执行：\n\n操作：{_mono(_path_verb('删除'))}\n"
    elif kind.startswith("path:"):
        head = f"检测到工作区外文件操作，需要您批准后才能执行：\n\n操作：{_mono(_path_verb('写入'))}\n"
    else:
        head = f"检测到需要确认的操作，需要您批准后才能执行：\n\n操作：`{shown}`\n"
    script_code = str(permission.get("script_code") or "").strip()
    if script_code:
        head += f"\nPython 脚本内容：\n{_mono(mask_secrets(script_code))}\n"

    cwd = str(permission.get("cwd") or "").strip()
    if kind.startswith("path:") and cwd and not display.startswith(("读取 ", "写入 ", "删除 ")):
        # 脚本里的动态写/删：先说清相对路径的基准目录，用户才判断得动
        head += f"当前目录：{_mono(cwd)}\n"
    if source:
        head += f"位置：{_mono(source)}\n"
    if summary:
        head += f"含义：{_mono(mask_secrets(summary))}\n"
    if risk:
        head += f"风险：{_risk_label(risk)}\n"
    if reason:
        head += f"判定理由：{_mono(mask_secrets(reason))}\n"
    head += f"判定编号：{permission['decision_id']}\n"

    target_label = _target_label(kind)
    if dynamic_kind == "opaque":
        if permission.get("scope_key"):
            # MCP 这类无规则类型的动作：记住 = 本会话放行整类操作
            return (
                f"{head}\n"
                f"「{APPROVE_LABEL}」仅本次会话放行；「{REMEMBER_LABEL}」本会话内放行该类"
                f"{target_label}（含其它参数），不写入持久规则。"
                f"「{REJECT_LABEL}」仅拦截本次执行。"
            )
        return (
            f"{head}\n"
            f"「{APPROVE_LABEL}」仅本次会话放行；运行时路径无法生成持久规则。"
            f"「{REJECT_LABEL}」仅拦截本次执行。"
        )

    brief = _command_brief(permission.get("command") or display)
    persist_desc = f"（{_mono(brief)}）" if brief else ""
    preview = approved_rule_preview(permission)
    if preview:
        # 明确写出将保存的规则粒度（如"精确匹配"），避免用户以为「一直允许」是宽泛放行；
        # 前缀 display 可能带凭据（如 URL 查询串 token=...），与其它卡片文本一样掩码。
        head += f"将保存的规则：{_mono(mask_secrets(preview))}\n"
    return (
        f"{head}\n"
        f"「{APPROVE_LABEL}」仅本次会话放行；「{REMEMBER_LABEL}」会写入此工作区的规则{persist_desc}，"
        f"下次自动放行匹配该规则的同类{target_label}（含委派给子代理；多段命令按段记录）；"
        f"「{REJECT_LABEL}」仅拦截本次执行。"
    )


def permission_placeholder_text(permission: dict[str, Any]) -> str:
    """工具返回给 LLM 的占位文本（配合 ``conclusion=Await(kind="approval")``）。"""
    kind = permission.get("kind", "command")
    target_label = _target_label(kind)
    target = str(permission.get("display") or permission.get("command") or "")
    dynamic_kind = str(permission.get("dynamic_kind") or "")
    hint = "该路径在运行时确定，无法生成持久规则；仅可请求本次会话批准。" if dynamic_kind == "opaque" else ""
    return (
        f"Error: 该{target_label}未命中允许规则，已被拦截，等待权限判定（自动判定或用户确认）。\n"
        f"{target_label}：`{mask_secrets(target)}`\n"
        f"判定编号：{permission.get('decision_id', '')}\n"
        f"拦截原因：{mask_secrets(permission.get('reason', ''))}\n\n"
        f"{hint}请勿原样重发；等待判定结果或用户决定。\n"
        f"如果你是子代理（worker/lite）：无法等待用户确认，请换用非拦截方式，或向父代理报告此操作。"
    )


# ─── 拒绝文案 ──────────────────────────────────────────────────────────

def denied_rule_text(permission: dict[str, Any], rule: dict[str, Any] | None) -> str:
    rule = rule or {}
    note = str(rule.get("note") or rule.get("display") or "命中黑名单")
    display = str(rule.get("display") or note)
    return (
        f"该操作被权限黑名单拒绝：{note}\n"
        f"操作：`{permission.get('command', '')}`\n"
        f"规则：{display}\n"
        f"判定编号：{permission.get('decision_id', '')}\n"
        f"（系统提示：不要改写命令绕过黑名单；请换方案或告知用户。）"
    )


def judge_deny_text(permission: dict[str, Any], summary: str, reason: str, alternative: str) -> str:
    alt = f"建议替代做法：{alternative}。" if alternative else ""
    return (
        f"该操作被权限判定拒绝：{reason}\n"
        f"含义：{summary or permission.get('command', '')}\n{alt}"
        f"判定编号：{permission.get('decision_id', '')}\n"
        f"（系统提示：不要原样重发；请按替代建议调整，或改用其他方式完成目标。）"
    )


def no_channel_text(permission: dict[str, Any], summary: str = "") -> str:
    meaning = f"（{summary}）" if summary else ""
    return (
        f"该操作需要用户确认{meaning}，但当前是自主执行的子代理，无询问通道。\n"
        f"操作：`{permission.get('command', '')}`\n"
        f"判定编号：{permission.get('decision_id', '')}\n"
        f"（系统提示：请换用非拦截方式，或向父代理报告此操作。）"
    )


def judge_unavailable_text(permission: dict[str, Any], error: str) -> str:
    return (
        f"自动判定暂不可用（{error}），已按保守策略拒绝。\n"
        f"操作：`{permission.get('command', '')}`\n"
        f"判定编号：{permission.get('decision_id', '')}\n"
        f"（系统提示：可稍后重试相同操作，或改用其他方式完成目标。）"
    )


def user_reject_hint(answer: str, permission: dict[str, Any] | None) -> str:
    summary = str((permission or {}).get("summary") or "").strip()
    meaning = f"（{summary}）" if summary else ""
    return (
        f"{answer}\n\n"
        f"（系统提示：用户拒绝了该操作{meaning}。请改用其他方式完成目标，不要原样重发。）"
    )
