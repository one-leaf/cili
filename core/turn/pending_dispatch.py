"""通用待答决议构造与提交辅助（Web 路由 / 旧接口兼容共用）。"""

from __future__ import annotations

from core.pending import (
    DECISIONS,
    KIND_APPROVAL,
    KIND_QUESTION,
    PendingExpired,
    PendingNotFound,
    PendingResolution,
)

_DECISION_OUTCOMES = {
    "approve": "approved",
    "remember": "remembered",
    "deny": "denied",
    "abort": "aborted",
}


class PendingRequestError(ValueError):
    """请求体与待答卡片类型不匹配。"""


def build_pending_resolution(
    kind: str,
    *,
    decision: str | None = None,
    answers: list[dict] | None = None,
    text: str | None = None,
    answer: str | None = None,
) -> PendingResolution:
    """按卡片 kind 校验请求体并构造决议（与旧协议字段语义一致）。"""
    if kind == KIND_QUESTION:
        if decision is not None:
            raise PendingRequestError("当前待答卡片不是审批卡，不接受 decision")
        free_text = text if text is not None else answer
        if answers is None and free_text is None:
            raise PendingRequestError("缺少答案：需要 answers 或 text 之一")
        if answers is not None:
            if not isinstance(answers, list) or not answers:
                raise PendingRequestError("answers 必须是非空数组")
            has_value = False
            for ans in answers:
                if not isinstance(ans, dict):
                    continue
                selected = ans.get("selected") or []
                custom = str(ans.get("custom") or "").strip()
                if selected or custom:
                    has_value = True
                    break
            if not has_value:
                raise PendingRequestError("答案不能为空")
        if answers is None and not str(free_text or "").strip():
            raise PendingRequestError("答案不能为空")
        return PendingResolution(
            outcome="answered",
            answers=answers,
            text=free_text,
            source="user",
        )

    if kind == KIND_APPROVAL:
        if answers is not None:
            raise PendingRequestError("当前待答卡片不是提问卡，不接受 answers")
        if decision is None and (text or answer):
            from core.approval.approval_cards import decision_from_text

            decision = decision_from_text(text if text is not None else answer)
        if decision not in DECISIONS:
            raise PendingRequestError("审批决定必须是 approve / remember / deny / abort")
        return PendingResolution(
            outcome=_DECISION_OUTCOMES[decision],
            decision=decision,
            source="user",
        )

    raise PendingRequestError(f"不支持通过通用接口处理的待答类型: {kind}")


def resolve_request_via_hub(
    hub,
    request_id: str,
    *,
    decision: str | None = None,
    answers: list[dict] | None = None,
    text: str | None = None,
    answer: str | None = None,
    source: str = "user",
) -> PendingResolution:
    """校验并提交到 live hub；异常由调用方映射 HTTP 状态码。"""
    item = hub.get(request_id)
    if item is None:
        raise PendingNotFound(f"待答请求不存在或已结算: {request_id}")
    resolution = build_pending_resolution(
        item.kind,
        decision=decision,
        answers=answers,
        text=text,
        answer=answer,
    )
    return hub.resolve(request_id, resolution, source=source)


__all__ = [
    "PendingRequestError",
    "PendingNotFound",
    "PendingExpired",
    "build_pending_resolution",
    "resolve_request_via_hub",
]
