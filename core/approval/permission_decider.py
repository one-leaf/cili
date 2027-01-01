"""共享权限判定策略 helper（autonomous 权限占位解析与 PermissionRuntime 共用）。

只放纯策略判断与小副作用函数，不依赖 runner / web / 接入端。
"""

from __future__ import annotations

from core.security.judge_prompt import HARD_RULE_SLUGS
from core.security.permission_state import approve_targets


def verdict_of(permission: dict) -> str:
    """占位的裁决类型：deny / ask / ai（缺省按 ai 处理）。"""
    return str(permission.get("verdict") or permission.get("mode") or "ai")


def teen_locked(teen) -> bool:
    """青少年模式严格审批且未解锁：非规则动作一律拒绝。"""
    if teen is None:
        return False
    return bool(teen.is_enabled() and teen.approval_strict() and not teen.is_unlocked())


def teen_unlocked(teen) -> bool:
    if teen is None:
        return False
    return bool(teen.is_enabled() and teen.is_unlocked())


def teen_denied_text(permission: dict) -> str:
    target = permission.get("command") or permission.get("path") or permission.get("kind", "")
    return (
        "青少年模式已开启：该操作需要家长授权。\n"
        f"操作：`{target}`\n"
        "请等待家长开启解锁窗口后重试。"
    )


def judge_allow_blocked_by_teen(decision, unlocked: bool) -> bool:
    """青少年解锁窗口内，高风险动作仍需家长逐次授权。"""
    return bool(unlocked and getattr(decision, "risk", "") == "high")


def soft_block_to_card(decision, has_channel: bool) -> bool:
    """判定器 SOFT block：有通道时由系统转审批卡，硬规则仍直接拒绝。"""
    return bool(
        decision.decision == "deny"
        and decision.source == "judge"
        and has_channel
        and getattr(decision, "category", "") not in HARD_RULE_SLUGS
    )


def judge_failure_outcome(decision) -> str:
    if getattr(decision, "error_kind", "") == "parse_error":
        return "judge-parse-error"
    return "judge-unavailable"


def record_judge_allow(store, permission: dict) -> None:
    """判定器 allow 的会话副作用（与用户批准同一口径）。"""
    if store is None:
        return
    store.approve(
        permission.get("decision_id", ""),
        str(permission.get("command") or ""),
        kind=permission.get("kind", "command"),
    )
    approve_targets(store, permission)


__all__ = [
    "judge_allow_blocked_by_teen",
    "judge_failure_outcome",
    "record_judge_allow",
    "soft_block_to_card",
    "teen_denied_text",
    "teen_locked",
    "teen_unlocked",
    "verdict_of",
]
