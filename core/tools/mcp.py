"""MCP 工具包装：把单个 MCP 工具桥接为 Cili 的同步 Tool。

连接管理在 ``core/mcp_client.py``；本模块只保留 ``MCPToolWrapper``。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any

from core.mcp_naming import _sanitize_mcp_tool_name
from core.tools.base import (
    UNTRUSTED_DATA_BEGIN,
    UNTRUSTED_DATA_END,
    Tool,
    ToolResult,
)
from core.tools.permission import (
    META_KEY,
    permission_decision_id,
    permission_placeholder_text,
)

# MCP 工具没有统一的能力声明，按名字识别写/执行类操作，至少让它们过审批门。
_WRITE_LIKE_MCP = re.compile(
    r"(write|create|update|delete|remove|send|post|put|patch|exec|run|shell|"
    r"command|upload|move|rename|insert|drop|set|apply|publish)",
    re.IGNORECASE,
)

if TYPE_CHECKING:
    from core.mcp_client import MCPProvider

class MCPToolWrapper(Tool):
    """把单个 MCP 工具包装为 Cili 的同步 Tool。

    关键设计：wrapper 只持 provider 引用 + 所属工作区、不持 session。每次
    execute 经 provider 取当前 session，因此 server 重连后 wrapper 自动使用新连接。
    """

    def __init__(
        self,
        provider: "MCPProvider",
        workspace_uuid: str,
        server_name: str,
        tool_name: str,
        description: str,
        parameters: dict,
        tool_timeout: int = 30,
        cwd: str = ".",
        permission_store=None,
        permission_rules=None,
        permission_policy=None,
        **kwargs,
    ):
        # 有意例外：不接收 session（见类 docstring，session 每次经 provider 现取）。
        # 权限三件套由 runner 注入，供写类 MCP 工具走审批占位。
        super().__init__(
            cwd=cwd, workspace_uuid=workspace_uuid,
            permission_store=permission_store,
            permission_rules=permission_rules,
            permission_policy=permission_policy,
        )
        self._provider = provider
        self._workspace_uuid = workspace_uuid
        self._server_name = server_name
        self._tool_name = tool_name  # 原始 MCP 工具名（call_tool 用）
        self._tool_timeout = tool_timeout
        self.name = _sanitize_mcp_tool_name(f"mcp_{server_name}_{tool_name}")
        base_description = description or tool_name
        self.description = (
            f"{base_description}\n\nLarge results are saved to a file; "
            "if the result is truncated, read the full text with `read_tool_result`."
        )
        self.parameters = parameters or {"type": "object", "properties": {}}

    def _approval_gate(self, kwargs: dict[str, Any]) -> ToolResult | None:
        """写/执行类 MCP 工具必须经过审批；只读工具沿用原有直通路径。"""
        if not _WRITE_LIKE_MCP.search(self._tool_name):
            return None
        payload = json.dumps(kwargs, sort_keys=True, ensure_ascii=False, default=str)
        decision_id = permission_decision_id(f"mcp:{self.name}:{payload}")
        store = self.permission_store
        if store is not None and store.is_approved(decision_id):
            return None
        approval = self._pending_permission(
            f"{self._server_name}.{self._tool_name}", decision_id, [], [],
            kind="mcp",
            reason="MCP 写/执行类工具需要确认",
            mode="ask",
        )
        if not self._permission_has_channel():
            return ToolResult(
                f"Error: MCP 工具 '{self.name}' 是写/执行类操作，需要审批通道；"
                "当前会话没有可用的审批通道，已拒绝",
                error=True,
            )
        return ToolResult(
            permission_placeholder_text(approval),
            completed=False,
            meta={META_KEY: approval},
        )

    def execute(self, **kwargs: Any) -> ToolResult:
        gate = self._approval_gate(kwargs)
        if gate is not None:
            return gate
        try:
            result = self._provider.run_in_loop(
                self._provider.execute_tool(
                    self._workspace_uuid, self._server_name, self._tool_name,
                    kwargs, self._tool_timeout,
                ),
                timeout=self._tool_timeout + 10,
            )
        except asyncio.TimeoutError:
            return ToolResult(
                f"Error: MCP tool '{self.name}' 调用超时（{self._tool_timeout} 秒）",
                error=True,
            )
        except Exception as exc:
            return ToolResult(f"Error: MCP tool '{self.name}' 调用失败: {exc}", error=True)

        if result.is_error:
            return result
        # 提示注入防护（SEC-18）：MCP 结果视为外部不可信数据
        return ToolResult(
            output=f"{UNTRUSTED_DATA_BEGIN}{result.output}{UNTRUSTED_DATA_END}"
        )
