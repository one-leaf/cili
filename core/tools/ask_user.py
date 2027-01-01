"""AskUserQuestion tool — Agent 主动向用户提问，收集决策信息。

工具工作线程内登记 ``kind="question"`` 待答项并阻塞等待，用户通过通用待答
接口 / IM 回复后原调用继续，返回真实答案 ToolResult。
"""

from __future__ import annotations

import secrets
from typing import Any

from core.pending import (
    KIND_QUESTION,
    AlreadyHandled,
    PendingInteraction,
    PendingNotFound,
    PendingResolution,
)
from core.pending.formatting import format_question_answers
from core.tools.base import Tool
from core.tools.call_context import current_tool_call
from core.tools.result import ToolResult


def _resolve_question_answer(item: PendingInteraction, resolution: PendingResolution) -> None:
    questions = (
        (item.card or {}).get("questions")
        or (item.payload or {}).get("questions")
        or []
    )
    if resolution.answers is not None:
        text = format_question_answers(questions, answers=resolution.answers)
    else:
        text = format_question_answers(questions, text=resolution.text or "")
    resolution.answer_text = text
    item.result_text = text


class AskUserTool(Tool):
    """主动向用户提问，支持多选和自由输入。"""

    placeholder_output = True  # 答案内联返回，不落外部输出文件
    suspends_before_execution = True

    name = "ask_user"
    prompt_guidelines = (
        "Resolve ambiguity yourself before asking; use `ask_user` only when the answer cannot be derived.",
        "Bundle all blocking questions into one call; never use `ask_user` for permission requests.",
    )
    description = (
        "Ask the user one or more multiple-choice questions to gather information, "
        "clarify ambiguity, understand preferences, or make decisions. "
        "Use this tool when you need user input before proceeding. "
        "Each question supports 2-6 options plus a free-text 'Other' input."
    )
    parameters = {
        "type": "object",
        "properties": {
            "questions": {
                "type": "array",
                "minItems": 1,
                "maxItems": 4,
                "description": "Questions to ask the user (1-4 questions).",
                "items": {
                    "type": "object",
                    "properties": {
                        "question": {
                            "type": "string",
                            "description": "The complete question text, ending with a question mark.",
                        },
                        "header": {
                            "type": "string",
                            "description": "Short label (max 12 chars) shown as a tag, e.g. 'Auth method', 'Library'.",
                        },
                        "options": {
                            "type": "array",
                            "minItems": 2,
                            "maxItems": 6,
                            "description": "Available choices (2-6). No 'Other' needed — added automatically.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "label": {
                                        "type": "string",
                                        "description": "Display text for the option (1-5 words).",
                                    },
                                    "description": {
                                        "type": "string",
                                        "description": "Explanation of what this option means or its tradeoffs.",
                                    },
                                },
                                "required": ["label", "description"],
                            },
                        },
                        "multi_select": {
                            "type": "boolean",
                            "description": "Set to true to allow selecting multiple options. Default: false.",
                        },
                    },
                    "required": ["question", "header", "options"],
                },
            }
        },
        "required": ["questions"],
    }

    def execute(self, **kwargs: Any) -> ToolResult:
        questions = kwargs.get("questions", [])
        if not questions:
            return ToolResult("Error: at least one question is required", error=True)

        ctx = current_tool_call()
        hub = getattr(ctx, "pending_hub", None) if ctx is not None else None
        if hub is None or ctx is None:
            return ToolResult(
                output="Error: ask_user 仅支持交互式挂起流程（缺少待答上下文）",
                error=True,
            )
        from core.interface_profile import pending_interaction_supported

        if not pending_interaction_supported(getattr(ctx, "interface", "")):
            return ToolResult(
                output="Error: 当前接口不支持交互式提问（无待答通道）",
                error=True,
            )
        return self._execute_suspended(hub, ctx, questions)

    def _execute_suspended(self, hub, ctx, questions: list[dict]) -> ToolResult:
        """登记待答项并原地等待；唤醒后返回真实工具结果。"""
        request_id = f"q_{secrets.token_hex(8)}"
        item = PendingInteraction(
            request_id=request_id,
            session_key=ctx.session_key,
            turn_id=ctx.turn_id,
            tool_use_id=ctx.tool_use_id,
            tool_name=self.name,
            call_index=ctx.call_index,
            kind=KIND_QUESTION,
            interface=ctx.interface,
            created_at=hub.now(),
            card={"questions": list(questions)},
            payload={"questions": list(questions)},
        )
        cancel_check = getattr(ctx, "is_cancelled", None)
        if callable(cancel_check) and cancel_check():
            return ToolResult(
                "Error: 用户已取消该问题（未回答）",
                error=True,
                meta={"outcome": "cancelled"},
            )
        epoch = getattr(hub, "cancel_epoch", 0)
        hub.register(item, handler=_resolve_question_answer)
        if (
            getattr(hub, "cancel_epoch", 0) != epoch
            or (callable(cancel_check) and cancel_check())
        ):
            # 取消发生在登记前/登记瞬间：立即自行结算，避免无人唤醒
            try:
                hub.cancel(request_id, outcome="cancelled", source="cancel")
            except (AlreadyHandled, PendingNotFound):
                pass
        ctx.mark_waiting("等待用户回答", "等待用户回答")
        try:
            resolution = hub.wait(request_id)
        finally:
            # 被动退出（异常 / 停止）时确保不留下孤儿待答项
            try:
                live = hub.get(request_id)
                if live is not None:
                    hub.cancel(request_id, outcome="cancelled", source="cancel")
            except Exception:  # noqa: BLE001 —— 清理失败不掩盖原结果
                pass

        outcome = getattr(resolution, "outcome", "") if resolution is not None else ""
        if resolution is None or outcome != "answered":
            label = {
                "cancelled": "用户已取消该问题（未回答）",
                "interrupted": "会话中断，该问题未回答",
            }.get(outcome, "该问题未获回答")
            return ToolResult(
                output=f"Error: {label}",
                error=True,
                meta={"outcome": outcome or "cancelled"},
            )
        answer_text = resolution.answer_text
        if answer_text is None:
            answer_text = format_question_answers(
                questions,
                answers=resolution.answers,
                text=resolution.text,
            )
        return ToolResult(
            output=answer_text or "(未提供答案)",
            meta={"outcome": "answered"},
        )
