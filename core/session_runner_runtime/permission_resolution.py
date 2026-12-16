"""审批占位解析：lite 判定分派、规则落盘、重执行与结果补发。

从 Loop 移出（与循环控制无关）：Loop 只调用 ``resolve_permission_results``。
"""

from __future__ import annotations

import logging

from core.approval.permission_settings import PermissionConfig, get_permission_config
from core.kernel.turn_context import as_turn_context
from core.security.permission_judge import JudgeDecision
from core.security.permission_rules import build_granted_rule, implied_path_rules
from core.security.permission_state import append_permission_audit, audit_action_fields
from core.session.session import get_turn_user_intent, recent_user_texts
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
)

logger = logging.getLogger(__name__)


def should_persist_judge_decision(decision, cfg, teen_unlocked: bool) -> bool:
    """判定器放行后是否允许自动落盘规则：只接受低风险 + 显式建议。"""
    return bool(
        cfg.judge.persist_allow
        and decision.risk == "low"
        and decision.source == "judge"
        and decision.suggested_rule
        and not teen_unlocked
    )

# ── lite 判定分派（设计 §3.1 ②③） ─────────────────────────────

def resolve_permission_results(runner, results: list[dict], tool_calls: list,
                               has_channel: bool) -> dict | None:
    """处理工具结果中的权限占位（META_KEY），返回待合成确认卡的 permission。

    占位携带 ``verdict``：
    - deny：黑名单/内置保护 → 直接拒绝 + 审计；
    - ask：跳过判定，有通道 → 确认卡；无通道 → 拒绝；
    - ai：调用 lite 判定器，按 allow/ask/deny 分派；allow 可落盘规则并重执行。
    同批多条 pending 只处理第一条（单槽语义不变）。
    """
    # runner 是显式入参（可能不是 self.runner：循环内按批传入）
    ctx = as_turn_context(runner)
    judge = getattr(runner, "permission_judge", None)
    rules = getattr(runner, "permission_rules", None)
    store = getattr(runner, "permission_store", None)
    cfg = getattr(runner, "permission_cfg", None)
    if cfg is None:
        cfg = get_permission_config(runner.config) if getattr(runner, "config", None) is not None else PermissionConfig()
    from core.teen.teen_mode import get_teen_mode

    teen = get_teen_mode()
    teen_active = teen.is_enabled() and teen.approval_strict()
    teen_unlocked = teen.is_enabled() and teen.is_unlocked()
    ask_permission: dict | None = None
    first = True
    for idx, result in enumerate(results):
        meta = result.get("_meta") or {}
        if META_KEY not in meta:
            continue
        # 占位的 tool_result 事件已在 executor 抑制；解析完由批循环补发最终结果
        meta["permission_resolved"] = True
        permission = meta.pop(META_KEY)
        meta.pop("completed", None)
        meta.pop("ask_user_completed", None)
        # 权限占位带的 Await(approval) 在这里已经被消费（下面按 verdict 重新裁决，
        # 需问人的走 ask_permission → 合成审批卡）。若留在 _meta，批循环会把
        # 它当成「模型自发占位」置 external_already，反而短路掉卡片合成。
        meta.pop("conclusion", None)
        if not first:
            result["is_error"] = True
            result["content"] = "该操作需要权限判定，本批仅处理一条，请稍后重试其余操作。"
            continue
        first = False

        if teen_active and not teen_unlocked:
            teen.audit("deny", action="permission",
                       target=str(permission.get("command") or permission.get("path") or "")[:200],
                       source="loop")
            teen.record_denied("permission")
            result["is_error"] = True
            result["content"] = (
                "青少年模式已开启：该操作需要家长授权。\n"
                f"操作：`{permission.get('command') or permission.get('path') or permission.get('kind', '')}`\n"
                "请等待家长开启解锁窗口后重试。"
            )
            continue

        verdict = str(permission.get("verdict") or permission.get("mode") or "ai")
        if verdict == "deny":
            result["is_error"] = True
            result["content"] = denied_rule_text(permission, permission.get("rule"))
            append_permission_audit(getattr(runner, "session_dir", None), "denied_rule", {
                "decision_id": permission.get("decision_id", ""),
                "tool": permission.get("tool", ""),
                "kind": permission.get("kind", "command"),
                **audit_action_fields(permission.get("command", "")),
                "rule": (permission.get("rule") or {}).get("id", ""),
            })
            continue

        if verdict == "ask":
            if not has_channel:
                result["is_error"] = True
                result["content"] = no_channel_text(permission, permission.get("summary", ""))
                continue
            permission["summary"] = permission.get("summary") or ""
            permission["risk"] = permission.get("risk") or "medium"
            permission["reason"] = permission.get("reason") or "权限设置：人工询问"
            permission["rule_display"] = (permission.get("rule") or {}).get("display", "")
            ask_permission = permission
            result["is_error"] = True
            result["content"] = "该操作需要用户确认，正在询问用户..."
            result.setdefault("_meta", {})["awaiting_approval"] = True
            continue

        # verdict == "ai"（或旧占位未带 verdict）
        if judge is not None and cfg.judge.intent_context:
            intent = get_turn_user_intent(
                getattr(runner, "session", None),
                getattr(runner, "current_turn_id", ""),
            )
            permission["user_intent"] = intent or recent_user_texts(
                getattr(runner, "messages", []))
        if judge is None:
            decision = JudgeDecision(decision="deny", summary="", reason="判定器缺失",
                                          source="failure", error="no judge")
        else:
            decision = judge.decide(permission)
        if decision.usage:
            try:
                ctx.update_usage(
                    input_tokens=decision.usage.get("input_tokens", 0),
                    output_tokens=decision.usage.get("output_tokens", 0),
                    api_calls=1,
                    cache_read_tokens=decision.usage.get("cache_read_tokens", 0),
                    cache_creation_tokens=decision.usage.get("cache_creation_tokens", 0),
                    model=decision.usage.get("model", ""),
                )
            except Exception:  # noqa: BLE001 —— 用量记账失败不影响判定本身
                logger.debug("[permission] 判定用量记账失败", exc_info=True)

        if decision.decision == "allow":
            if teen_unlocked and decision.risk == "high":
                result["is_error"] = True
                result["content"] = judge_deny_text(
                    permission, decision.summary,
                    f"青少年模式：高风险动作需家长逐次授权（risk={decision.risk}）",
                    decision.alternative)
                continue
            persistable = (
                rules is not None
                and should_persist_judge_decision(decision, cfg, teen_unlocked)
            )
            if persistable:
                built = build_granted_rule(
                    kind=permission.get("kind", "command"), tool=permission.get("tool", "*"),
                    action=str(permission.get("command") or ""), decision="allow",
                    suggested=decision.suggested_rule, granted_by="judge",
                    summary=decision.summary, decision_id=permission.get("decision_id", ""),
                    strict=True)
                if built.rule:
                    for rule in built.rules:
                        rules.add_rule(rule)
                    for extra in implied_path_rules(
                            permission.get("targets") or [], "judge",
                            permission.get("decision_id", ""), strict=True):
                        rules.add_rule(extra)
                    append_permission_audit(getattr(runner, "session_dir", None),
                                            "rule_persisted", {
                        "decision_id": permission.get("decision_id", ""),
                        "rule_id": built.rule.get("id", ""),
                        "match": built.rule.get("match", {}),
                        "risk": decision.risk,
                    })
                elif built.reason:
                    logger.info(f"[permission] 判定放行未落盘：{built.reason}")
            if store:
                store.approve(permission.get("decision_id", ""),
                              str(permission.get("command") or ""),
                              kind=permission.get("kind", "command"))
            # 原地重执行（规则/会话批准此时放行），结果替换占位
            tc = next((t for t in tool_calls if t.id == result.get("tool_use_id")), None)
            if tc is not None:
                new_result = ctx.execute_tool(tc.name, tc.parse_arguments(), tc.id)
                nmeta = new_result.get("_meta") or {}
                if META_KEY in nmeta:
                    nmeta.pop(META_KEY, None)
                    nmeta.pop("completed", None)
                    nmeta.pop("ask_user_completed", None)
                    new_result["is_error"] = True
                    new_result["content"] = "判定放行后重执行仍被拦截，已终止自动重试。"
                    # 该结果同样是未发出的占位，由批循环补发
                    nmeta["permission_resolved"] = True
                results[idx] = new_result
        elif decision.decision == "ask" and has_channel:
            permission["summary"] = decision.summary
            permission["risk"] = decision.risk
            permission["reason"] = decision.reason
            permission["rule_display"] = (decision.suggested_rule or {}).get("display", "")
            ask_permission = permission
            result["is_error"] = True
            result["content"] = "该操作需要用户确认，正在询问用户..."
            result.setdefault("_meta", {})["awaiting_approval"] = True
        else:
            result["is_error"] = True
            if decision.source == "failure":
                result["content"] = judge_unavailable_text(permission, decision.error)
            elif decision.decision == "ask":
                result["content"] = no_channel_text(permission, decision.summary)
            else:
                result["content"] = judge_deny_text(permission, decision.summary,
                                                    decision.reason, decision.alternative)
    return ask_permission

@staticmethod
def emit_resolved_permission_result(runner, result: dict) -> None:
    """权限占位解析后的补发：ask 留给审批卡，其余发最终结果。

    executor 对权限门占位抑制了 on_tool_result（当时判定未知），否则前端会
    先收到「等待权限判定」再没有后续，deny 时看不到任何结果。
    """
    meta = result.get("_meta") or {}
    if not meta.pop("permission_resolved", False):
        return
    if meta.get("awaiting_approval"):
        return
    content = result.get("content")
    # 与执行路径同一格式（截断 + 参数顺序），共用 executor 模块的函数
    from core.session_runner_runtime.executor import emit_tool_result

    emit_tool_result(
        runner.sink,
        str(meta.get("tool_name") or ""),
        content if isinstance(content, str) else "",
        bool(result.get("is_error")),
        str(result.get("tool_use_id") or ""),
    )
