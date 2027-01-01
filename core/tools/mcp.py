"""MCP 工具包装：把单个 MCP 工具桥接为 Cili 的同步 Tool。

连接管理在 ``core/mcp/mcp_client.py``；本模块只保留 ``MCPToolWrapper``。
"""

from __future__ import annotations

import asyncio
import json
import re
from typing import TYPE_CHECKING, Any

from core.mcp.mcp_naming import _sanitize_mcp_tool_name
from core.tools.base import (
    UNTRUSTED_DATA_BEGIN,
    UNTRUSTED_DATA_END,
    Tool,
)
from core.tools.permission import permission_decision_id
from core.tools.result import ToolResult

# MCP 工具没有统一的能力声明：拆成 token 判断，读类只有在没有破坏性动词时放行。
_READ_TOKENS = frozenset({
    "get", "list", "search", "read", "query", "fetch", "find", "describe",
    "status", "show", "count", "exists", "check", "validate", "preview",
    "lookup", "view", "echo", "ping",
})
_WRITE_TOKENS = frozenset({
    "write", "create", "update", "delete", "remove", "send", "post", "put",
    "patch", "exec", "execute", "run", "shell", "command", "upload", "move",
    "rename", "insert", "drop", "set", "apply", "publish", "merge", "close",
    "add", "comment", "approve", "assign", "archive", "enable", "disable",
    "start", "stop", "restart", "cancel", "invite", "share", "grant", "revoke",
    "transfer", "submit", "commit", "push", "label", "lock", "unlock", "pin",
    "mark", "resolve", "reopen",
})
# run/set 单独处理：run_query 是只读，get_settings 不应因 set 被误伤。
_DESTRUCTIVE_TOKENS = _WRITE_TOKENS - {"run", "set"}


def _tool_name_tokens(name: str) -> list[str]:
    """MCP 工具名拆 token：支持 snake_case、kebab-case 与 camelCase。"""
    spaced = re.sub(r"(?<=[a-z0-9])(?=[A-Z])", "_", name or "")
    return [t.lower() for t in re.split(r"[^A-Za-z0-9]+", spaced) if t]


def _is_write_like(name: str) -> bool:
    tokens = _tool_name_tokens(name)
    destructive = any(t in _DESTRUCTIVE_TOKENS for t in tokens)
    if not destructive and tokens and tokens[0] == "set":
        destructive = True
    if not destructive and any(t in _READ_TOKENS for t in tokens):
        return False
    if any(t in _WRITE_TOKENS for t in tokens):
        return True
    # 未知能力词默认要求审批（fail-closed）：eval/request/invoke/sql 等
    # 名字里没有读写 token，不能因为分类不出来就直通。
    return True

if TYPE_CHECKING:
    from core.mcp.mcp_client import MCPProvider

class MCPToolWrapper(Tool):
    """把单个 MCP 工具包装为 Cili 的同步 Tool。

    关键设计：wrapper 只持 provider 引用 + 所属工作区、不持 session。每次
    execute 经 provider 取当前 session，因此 server 重连后 wrapper 自动使用新连接。
    """

    permission_gated = True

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
        # 目录渲染用原始描述（不含下方追加的 read_tool_result 提示）；空串表示无摘要
        self._original_description = description or ""
        self.description = (
            f"{base_description}\n\nLarge results are saved to a file; "
            "if the result is truncated, read the full text with `read_tool_result`."
        )
        self.parameters = parameters or {"type": "object", "properties": {}}

    def _session_id(self) -> str:
        """本会话内放行整个 MCP 工具的批准键（不含 payload）。"""
        return permission_decision_id(f"mcp-tool:{self.name}")

    def _approval_gate(self, kwargs: dict[str, Any]) -> ToolResult | None:
        """写/执行类 MCP 工具必须经过审批；只读工具沿用原有直通路径。

        MCP 没有可落盘的规则类型，只支持两级会话批准：
        - 本次调用（payload 哈希）：默认粒度；
        - 本会话放行整个工具（``_session_id``）：用户显式选择后才生效。
        """
        if not _is_write_like(self._tool_name):
            return None
        payload = json.dumps(kwargs, sort_keys=True, ensure_ascii=False, default=str)
        decision_id = permission_decision_id(f"mcp:{self.name}:{payload}")
        payload_summary = payload[:300]
        # MCP 目前没有可落盘的规则类型：卡片必须如实说「仅本次会话」。
        return self._gate().approval_intent(
            command=f"{self._server_name}.{self._tool_name} {payload_summary}"[:500],
            decision_id=decision_id,
            kind="mcp",
            reason="MCP 写/执行类工具需要确认",
            summary=f"参数：{payload_summary}",
            no_channel_text=(
                f"Error: MCP 工具 '{self.name}' 是写/执行类操作，需要审批通道；"
                "当前会话没有可用的审批通道，已拒绝"
            ),
            dynamic_kind="opaque",
            scope_key=self._session_id(),
        )

    def _missing_required(self, kwargs: dict[str, Any]) -> list[str]:
        params = self.parameters if isinstance(self.parameters, dict) else {}
        required = params.get("required") if isinstance(params.get("required"), list) else []
        return [str(k) for k in required if kwargs.get(k) in (None, "")]

    def execute(self, **kwargs: Any) -> ToolResult:
        # 先做 schema required 校验：参数注定不合法的调用不应弹审批卡。
        missing = self._missing_required(kwargs)
        if missing:
            return ToolResult(
                f"Error: MCP tool '{self.name}' 缺少必填参数：{', '.join(missing)}",
                error=True,
            )
        gate = self._approval_gate(kwargs)
        if gate is not None:
            return gate
        # _approval_gate 对只读工具 / 已批准路径直接返回 None（未经过审批门），
        # 这里统一取执行准入（已准入时幂等）
        blocked = self._gate().enter_admission()
        if blocked is not None:
            return blocked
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
