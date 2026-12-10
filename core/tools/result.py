"""ToolResult — 工具执行结果（含新旧接口兼容层）。"""

from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class Conclude:
    """工具提议结束本回合：本步之后不再发起请求。"""

    reason: str


@dataclass(frozen=True)
class Await:
    """工具提议结束并等待外部输入。

    ``kind``：ask_user（提问卡）/ approval（审批占位）/ agent_wait（预留）。
    """

    kind: str


Conclusion = Conclude | Await | None


class ToolResult:
    """Result of a tool execution.

    Supports both old and new interfaces for backward compatibility:

    New interface (recommended):
        blocks: list[ContentBlock] - typed content blocks
        is_error: bool - whether this is an error result
        meta: dict - optional structured metadata for UI
        completed: bool | None - placeholder lifecycle:
            None (default): normal tool result, no loop pause
            False: placeholder mode, agent loop exits (waiting for external input)
            True: placeholder completed (result written back)

    Old interface (backward compat):
        output: str - plain text output (converted to [TextBlock(text=output)])
        error: bool - alias for is_error
        content: list[dict] - legacy multimodal content (deprecated)
        wait_for_user: bool - deprecated alias for completed=False

    Examples:
        # Normal tool result
        ToolResult(output="some text")
        ToolResult(output="error", error=True)

        # Placeholder mode (ask_user, agent)
        ToolResult(output="执行中...", completed=False, meta={"exec_id": "..."})
    """

    def __init__(
        self,
        output: str = "",
        error: bool = False,
        content: list[dict] | None = None,
        # New interface
        blocks: list | None = None,
        is_error: bool = False,
        meta: dict | None = None,
        completed: bool | None = None,
        conclusion: Conclusion = None,
    ):
        # Normalize error flags
        self.is_error = is_error or error
        # 兼容层：completed=False 映射成 Await(approval)。
        # 六个构造点仍写 completed=False，落盘 _meta 协议也不变；
        # 循环改读 conclusion，不再从布尔值推断控制流。
        if conclusion is None and completed is False:
            conclusion = Await(kind="approval")
        self.conclusion = conclusion
        self.completed = completed

        # Convert old interface to new interface
        if blocks is not None:
            self.blocks = blocks
        elif content:
            from core.llm.types import block_from_dict
            self.blocks = [block_from_dict(b) for b in content if isinstance(b, dict)]
            # If output also provided (old-style multimodal), prepend as text description
            if output:
                from core.llm.types import TextBlock
                self.blocks.insert(0, TextBlock(text=output))
        elif output:
            from core.llm.types import TextBlock
            self.blocks = [TextBlock(text=output)]
        else:
            self.blocks = []

        # Store meta
        self.meta = meta

    @property
    def output(self) -> str:
        """Backward compat: extract text from blocks."""
        from core.llm.types import TextBlock
        return "".join(
            block.text for block in self.blocks
            if isinstance(block, TextBlock)
        )

    @property
    def error(self) -> bool:
        """Backward compat alias for is_error."""
        return self.is_error

    def __repr__(self) -> str:
        return f"ToolResult(blocks={self.blocks!r}, is_error={self.is_error})"
