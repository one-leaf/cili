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

    ``kind``：workflow_inputs（工作流运行表单）/ approval（autonomous 权限占位）。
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
        conclusion: Conclude | Await | None - 工具对回合的控制建议：
            None（默认）：正常结果，回合继续
            Await(kind)：本回合等外部输入（workflow_inputs / autonomous approval）
            Conclude(reason)：本回合到此为止

    Old interface (backward compat):
        output: str - plain text output (converted to [TextBlock(text=output)])
        error: bool - alias for is_error
        content: list[dict] - legacy multimodal content

    Examples:
        # Normal tool result
        ToolResult(output="some text")
        ToolResult(output="error", error=True)

        # 等待外部输入（工作流运行表单）
        ToolResult(output="Waiting for workflow inputs...", conclusion=Await(kind="workflow_inputs"))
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
        conclusion: Conclusion = None,
    ):
        # Normalize error flags
        self.is_error = is_error or error
        self.conclusion = conclusion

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
