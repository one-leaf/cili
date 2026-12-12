"""Tool registry - re-exports and factory functions."""

from __future__ import annotations

from core.config import Config
from core.tools.agent import AgentTool
from core.tools.base import Tool, ToolResult
from core.tools.registry import (
    TOOL_REGISTRY,
    create_tools,
    get_tool_by_name,
    register_tool,
    tool_factory,
)

# 装配点：AgentTool 依赖 session_runner，不能由 registry 顶层导入（会成环）。
register_tool(AgentTool, tool_factory(AgentTool, needs_config=True, needs_permission=True))

__all__ = [
    "Config",
    "Tool",
    "ToolResult",
    "TOOL_REGISTRY",
    "create_tools",
    "get_tool_by_name",
]
