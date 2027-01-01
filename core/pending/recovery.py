"""崩溃恢复纯函数：pending 记录 → 待执行修复指令（不做任何 IO / import 其它模块）。"""

from __future__ import annotations

from typing import Any, Iterable

from .model import (
    KIND_APPROVAL,
    STATE_PENDING,
    STATE_RESOLVED,
    STATE_RESOLVING,
    PendingInteraction,
)

# 指令 action
ACTION_APPEND_RESULT = "append_result"
ACTION_AUDIT_DECIDED = "audit_decided"
ACTION_CLEAR_STORE = "clear_store"

# 恢复结果文本由会话 / 权限适配层按 outcome 映射；这里只给语义字段


def _record_to_item(record: PendingInteraction | dict[str, Any]) -> PendingInteraction:
    if isinstance(record, PendingInteraction):
        return record
    return PendingInteraction.from_record(record)


def recovery_directives(
    records: Iterable[PendingInteraction | dict[str, Any]],
    live_ids: Iterable[str] = (),
) -> list[dict[str, Any]]:
    """把 pending.json 中无活动等待者的记录转成修复指令列表。

    每条指令包含 ``request_id / tool_use_id / tool_name / kind / state / action``
    以及对应语义字段（``outcome`` / ``decision`` / ``audit``）。会话加载层按
    ``tool_use_id`` 是否已有 ``tool_result`` 去重后落盘，不重放任何工具。
    """
    live = {str(x) for x in live_ids}
    directives: list[dict[str, Any]] = []
    for record in records:
        item = _record_to_item(record)
        if not item.request_id or item.request_id in live:
            continue
        base = {
            "request_id": item.request_id,
            "tool_use_id": item.tool_use_id,
            "tool_name": item.tool_name,
            "kind": item.kind,
            "state": item.state,
            "decision": item.decision,
            "outcome": item.outcome,
        }
        if item.state == STATE_RESOLVING:
            decision = item.decision
            if item.kind == KIND_APPROVAL:
                if decision == "deny":
                    outcome = "denied"
                    audit = {"outcome": "denied", "source": "restart"}
                elif decision == "abort":
                    outcome = "aborted"
                    audit = {"outcome": "aborted", "source": "restart"}
                else:
                    # approve / remember：规则可能已落盘但工具未执行；补审计 decided，结果按未执行
                    outcome = "interrupted"
                    audit = {
                        "outcome": "interrupted",
                        "source": "restart",
                        "decision": decision,
                    }
                    if decision == "remember":
                        audit["rule_maybe_persisted"] = True
            else:
                outcome = "interrupted"
                audit = None
            directives.append({
                **base,
                "action": ACTION_APPEND_RESULT,
                "outcome": outcome,
                "not_executed": True,
                "audit": audit,
                "audit_missing_decided": audit is not None,
            })
            continue

        if item.state == STATE_PENDING:
            if item.kind == KIND_APPROVAL:
                outcome = "interrupted"
                audit = {"outcome": "interrupted", "source": "restart"}
            else:
                outcome = "interrupted"
                audit = None
            directives.append({
                **base,
                "action": ACTION_APPEND_RESULT,
                "outcome": outcome,
                "not_executed": True,
                "audit": audit,
                "audit_missing_decided": audit is not None,
            })
            continue

        if item.state == STATE_RESOLVED:
            # resolved 但结果未落盘（极窄窗口）：按记录 outcome 补结果，不重放工具
            outcome = item.outcome or "interrupted"
            unknown_outcome = False
            audit = None
            audit_missing = False
            if item.kind == KIND_APPROVAL:
                payload = item.payload if isinstance(item.payload, dict) else {}
                permission = (
                    payload.get("permission")
                    if isinstance(payload.get("permission"), dict)
                    else payload
                )
                if outcome in ("approved", "remembered", "auto_allowed"):
                    # 已放行且工具可能已执行：不能当成未执行，降级为结果未知
                    unknown_outcome = True
                if permission.get("audit_unpaired"):
                    audit = {"outcome": outcome, "source": "restart"}
                    if item.decision:
                        audit["decision"] = item.decision
                        if item.decision == "remember":
                            audit["rule_maybe_persisted"] = True
                    audit_missing = True
            directives.append({
                **base,
                "action": ACTION_APPEND_RESULT,
                "outcome": outcome,
                "unknown_outcome": unknown_outcome,
                "not_executed": not unknown_outcome,
                "result_text": item.result_text,
                "audit": audit,
                "audit_missing_decided": audit_missing,
            })
            continue

        # 未知状态：保守按中断处理
        directives.append({
            **base,
            "action": ACTION_APPEND_RESULT,
            "outcome": "interrupted",
            "not_executed": True,
            "audit": {"outcome": "interrupted", "source": "restart"}
            if item.kind == KIND_APPROVAL else None,
            "audit_missing_decided": item.kind == KIND_APPROVAL,
        })
    if not live and directives:
        directives.append({"action": ACTION_CLEAR_STORE})
    # 也处理「只有遗留记录但全部已在 live」的情况：不清理（仍在进行中）
    return directives


def dangling_tool_use_directive(tool_use_id: str, *, tool_name: str = "") -> dict[str, Any]:
    """非 pending 的 dangling tool_use：按「结果未知」修复（区别于未执行）。"""
    return {
        "action": ACTION_APPEND_RESULT,
        "request_id": "",
        "tool_use_id": tool_use_id,
        "tool_name": tool_name,
        "kind": "unknown",
        "state": "dangling",
        "outcome": "unknown",
        "not_executed": False,
        "unknown_outcome": True,
        "audit": None,
        "audit_missing_decided": False,
    }
