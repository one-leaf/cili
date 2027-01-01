"""autonomous 权限占位解析：判定分派、结果补发与重执行。

交互式工具走 ``PermissionRuntime`` 原地挂起；本模块只服务 worker/lite
autonomous 角色（无询问通道：allow 重执行，ask/deny 拒绝）。
"""

from __future__ import annotations

import logging

from core.approval.permission_decider import (
    judge_allow_blocked_by_teen,
    judge_failure_outcome,
    record_judge_allow,
    teen_denied_text,
    teen_locked,
    teen_unlocked,
    verdict_of,
)
from core.kernel.turn_context import as_turn_context
from core.security.permission_context import build_judge_context
from core.security.permission_judge import JudgeDecision
from core.security.permission_state import (
    append_permission_audit,
    audit_action_fields,
)
from core.tools.permission import (
    META_KEY,
    denied_rule_text,
    judge_deny_text,
    judge_unavailable_text,
    no_channel_text,
)

logger = logging.getLogger(__name__)


# ── lite 判定分派（设计 v2 §4 / §6） ──────────────────────────

def resolve_permission_results(runner, results: list[dict], tool_calls: list) -> None:
    """处理 autonomous 工具结果中的权限占位（META_KEY）。

    占位携带 ``verdict``：
    - deny：黑名单/内置保护 → 直接拒绝 + 审计；
    - ask：无询问通道 → 拒绝；
    - ai：调用判定器，allow 直接重执行；其余按失败/拒绝落结果。
    """
    # runner 是显式入参（可能不是 self.runner：循环内按批传入）
    ctx = as_turn_context(runner)
    judge = getattr(runner, "permission_judge", None)
    store = getattr(runner, "permission_store", None)
    from core.teen.teen_mode import get_teen_mode

    teen = get_teen_mode()

    for idx, result in enumerate(results):
        meta = result.get("meta") or {}
        if META_KEY not in meta:
            continue
        # 占位的 tool_result 事件已在 executor 抑制；解析完由批循环补发最终结果
        meta["permission_resolved"] = True
        permission = meta.pop(META_KEY)
        meta.pop("completed", None)
        meta.pop("ask_user_completed", None)
        meta.pop("conclusion", None)

        if teen_locked(teen):
            teen.audit("deny", action="permission",
                       target=str(permission.get("command") or permission.get("path") or "")[:200],
                       source="loop")
            teen.record_denied("permission")
            result["is_error"] = True
            result["content"] = teen_denied_text(permission)
            continue

        verdict = verdict_of(permission)
        if verdict == "deny":
            result["is_error"] = True
            result["content"] = denied_rule_text(permission, permission.get("rule"))
            result.setdefault("meta", {})["outcome"] = "blocked-by-permissions"
            append_permission_audit(getattr(runner, "session_dir", None), "denied_rule", {
                "decision_id": permission.get("decision_id", ""),
                "tool": permission.get("tool", ""),
                "kind": permission.get("kind", "command"),
                **audit_action_fields(permission.get("command", "")),
                "rule": (permission.get("rule") or {}).get("id", ""),
            })
            continue

        if verdict == "ask":
            result["is_error"] = True
            result["content"] = no_channel_text(permission, permission.get("summary", ""))
            continue

        # verdict == "ai"（或旧占位未带 verdict）
        if judge is None:
            decision = JudgeDecision(
                decision="deny", summary="", reason="判定器缺失",
                source="failure", error="no judge", error_kind="config_error",
            )
        else:
            judge_ctx = build_judge_context(runner, permission, tool_calls, result)
            decision = judge.decide(permission, judge_ctx)
        if decision.usage:
            try:
                ctx.update_usage(
                    input_tokens=decision.usage.get("input_tokens", 0),
                    output_tokens=decision.usage.get("output_tokens", 0),
                    api_calls=decision.usage.get("api_calls", 1),
                    cache_read_tokens=decision.usage.get("cache_read_tokens", 0),
                    cache_creation_tokens=decision.usage.get("cache_creation_tokens", 0),
                    model=decision.usage.get("model", ""),
                )
            except Exception:  # noqa: BLE001 —— 用量记账失败不影响判定本身
                logger.debug("[permission] 判定用量记账失败", exc_info=True)

        if decision.decision == "allow":
            if judge_allow_blocked_by_teen(decision, teen_unlocked(teen)):
                result["is_error"] = True
                result["content"] = judge_deny_text(
                    permission, decision.summary,
                    f"青少年模式：高风险动作需家长逐次授权（risk={decision.risk}）",
                    decision.alternative)
                continue
            record_judge_allow(store, permission)
            # 原地重执行（规则/会话批准此时放行），结果替换占位
            tc = next((t for t in tool_calls if t.id == result.get("tool_use_id")), None)
            if tc is not None:
                new_result = ctx.execute_tool(tc.name, tc.parse_arguments(), tc.id)
                nmeta = new_result.get("meta") or {}
                if META_KEY in nmeta:
                    nmeta.pop(META_KEY, None)
                    nmeta.pop("completed", None)
                    nmeta.pop("ask_user_completed", None)
                    new_result["is_error"] = True
                    new_result["content"] = "判定放行后重执行仍被拦截，已终止自动重试。"
                    # 该结果同样是未发出的占位，由批循环补发
                    nmeta["permission_resolved"] = True
                results[idx] = new_result
        else:
            result["is_error"] = True
            if decision.source == "failure":
                result["content"] = judge_unavailable_text(permission, decision.error)
                result.setdefault("meta", {})["outcome"] = judge_failure_outcome(decision)
            elif decision.decision == "ask":
                result["content"] = no_channel_text(permission, decision.summary)
            else:
                result["content"] = judge_deny_text(permission, decision.summary,
                                                    decision.reason, "")
                result.setdefault("meta", {})["outcome"] = "judge-blocked"


def emit_resolved_permission_result(runner, result: dict) -> None:
    """权限占位解析后的补发最终结果。

    executor 对权限门占位抑制了 on_tool_result（当时判定未知），否则前端会
    先收到「等待权限判定」再没有后续，deny 时看不到任何结果。
    """
    meta = result.get("meta") or {}
    if not meta.pop("permission_resolved", False):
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
