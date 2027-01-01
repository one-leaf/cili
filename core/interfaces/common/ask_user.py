"""QQ/微信共用的 ask_user 编号渲染与回映射。

渲染与回映射是**一对**：``render_questions`` 的编号必须和 ``resolve_answer``
的解析一致，所以放在同一模块。
"""

from __future__ import annotations


def questions_of(session, tool_use_id: str) -> list[dict]:
    """从会话里取某个 ask_user 工具调用的 questions。"""
    for msg in session.messages:
        if msg.get("role") != "assistant":
            continue
        content = msg.get("content", [])
        if not isinstance(content, list):
            continue
        for block in content:
            if block.get("type") in ("tool_use", "tool_call") and block.get("id") == tool_use_id:
                return list((block.get("input") or {}).get("questions") or [])
    return []


def resolve_answer(runner, content: str) -> str:
    """ask_user 用编号文本渲染；用户回 "1" 时映射回选项 label。

    审批卡的三档中文 label 也走这条路——``inject_ask_user_answer`` 靠
    ``endswith(APPROVE_LABEL/REMEMBER_LABEL)`` 判定，所以必须先还原成 label。

    **只在「恰好一个问题」时做映射**：多问题时编号在每个问题内重新开始，
    单个数字是歧义的——与其猜错，不如原样透传（模型会看到用户就回了 "1"，
    可以据此再问一次）。
    """
    if not content or not content.strip().isdigit():
        return content
    from core.approval.approval_cards import find_pending_ask_user

    pending = find_pending_ask_user(runner.session)
    if not pending:
        return content
    questions = questions_of(runner.session, pending)
    if len(questions) != 1:
        return content
    idx = int(content.strip()) - 1
    options = questions[0].get("options") or []
    if 0 <= idx < len(options):
        return str(options[idx].get("label") or content)
    return content


def render_questions(tool_input: dict) -> str:
    """把 ask_user 的 questions 渲染成编号 markdown（用户回 "1"/"2" 即可）。"""
    questions = (tool_input or {}).get("questions") or []
    if not questions:
        return ""
    single = len(questions) == 1
    lines = ["", "---", ""]
    for qi, q in enumerate(questions, start=1):
        text = q.get("question") or ""
        lines.append(f"**{text}**" if single else f"**{qi}. {text}**")
        options = q.get("options") or []
        for oi, opt in enumerate(options, start=1):
            label = opt.get("label") or ""
            desc = opt.get("description") or ""
            lines.append(f"{oi}. {label} — {desc}" if desc else f"{oi}. {label}")
        lines.append("")
    if single:
        lines.append("_回复序号即可（如 `1`），也可直接输入其他内容。_")
    else:
        # 多问题时编号在每个问题内重新开始，单个数字有歧义——让用户按
        # 「问题序号: 选项」回答，inbound 侧只在单问题时才自动映射。
        lines.append("_请按 `问题序号: 选项序号` 回复（如 `1: 2`），也可直接输入其他内容。_")
    return "\n".join(lines) + "\n"


_APPROVAL_OUTCOME = {
    "approve": "approved",
    "remember": "remembered",
    "deny": "denied",
    "abort": "aborted",
}


def try_resolve_live_pending(runner, content: str) -> bool:
    """新流程（工具线程原地挂起）：把入站文本作为队首待答项答案提交。

    返回 True 表示该消息已被消费（原回合继续，不再开启新回合）；
    没有 live pending、队首不是提问 / 审批卡，或文本不是有效审批决定时返回
    False，走原有入站回合流程（由接入端排队 / 提示）。
    """
    try:
        from core.pending import (
            KIND_APPROVAL,
            KIND_QUESTION,
            AlreadyHandled,
            PendingNotFound,
            PendingResolution,
        )
        from core.pending.formatting import map_choice_text
        from core.pending.lookup import live_pending

        hub = live_pending(runner)
        if hub is None:
            return False
        request_id = hub.head_request_id()
        item = hub.get(request_id) if request_id else None
        if item is None:
            return False
        questions = item.to_card().questions
        if item.kind == KIND_QUESTION:
            mapped = map_choice_text(questions, content)
            resolution = PendingResolution(
                outcome="answered", text=mapped, source="user",
            )
        elif item.kind == KIND_APPROVAL:
            from core.approval.approval_cards import (
                decision_from_text,
                is_decision_text,
            )

            mapped = map_choice_text(questions, content)
            if not is_decision_text(mapped):
                return False
            decision = decision_from_text(mapped)
            resolution = PendingResolution(
                outcome=_APPROVAL_OUTCOME.get(decision, "denied"),
                decision=decision,
                source="user",
            )
        else:
            return False
        try:
            hub.resolve(request_id, resolution, source="user")
        except (AlreadyHandled, PendingNotFound):
            return False
        return True
    except Exception:  # noqa: BLE001 —— 检查/提交失败退回普通入站流程
        import logging

        logging.getLogger(__name__).debug("[ask-user] live pending 结算失败", exc_info=True)
        return False
