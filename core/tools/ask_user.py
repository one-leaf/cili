"""AskUserQuestion tool — Agent 主动向用户提问，收集决策信息。

设计：工具返回 completed=False 的 ToolResult，Agent 循环退出。
前端检测到 ask_user 后渲染选择面板，用户提交后作为新 user message 继续循环。
占位符与审批卡流程在 ``core/approval_cards.py``。
"""

from __future__ import annotations

from typing import Any

from core.tools.base import Tool
from core.tools.result import Await, ToolResult


class AskUserTool(Tool):
    """主动向用户提问，支持多选和自由输入。"""

    placeholder_output = True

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

        # 问卷式等待：前端渲染问题卡，用户提交后作为新消息进来。
        # kind=ask_user 与审批占位（approval）区分开——两者都让回合挂起，
        # 但一个由用户答题恢复、一个由审批决定恢复。
        return ToolResult(
            output="Waiting for user input...",
            completed=False,
            conclusion=Await(kind="ask_user"),
        )

