"""MCP 按需加载：加载器工具与 system 目录渲染。

on-demand 服务器的工具加载前不进入 runner 工具池；每台服务器注册一个常驻
加载器（``mcp_{server}_load_tools``），目录作为 system prompt 动态块
``mcp_catalog`` 渲染。加载器与目录共用门控（由 SessionRunner 决定是否创建/
渲染）。
"""

from __future__ import annotations

import logging
from typing import Any, Callable

from core.mcp.mcp_naming import _sanitize_mcp_tool_name
from core.tools.base import Tool
from core.tools.result import ToolResult

logger = logging.getLogger(__name__)

# 目录块 UTF-8 字节软上限与单工具摘要长度（设计文档 §6.2）
MCP_CATALOG_MAX_BYTES = 8192
MCP_CATALOG_SUMMARY_MAX_CHARS = 160
# 超预算时二级压缩的摘要长度（仍超则只留工具名）
MCP_CATALOG_SHORT_SUMMARY_CHARS = 24
# 服务器自有同名工具不列入目录
MCP_OWN_LOADER_TOOL = "load_tools"


def resolve_loader_tool_name(server_name: str, existing_names: set[str] | None = None) -> str:
    """为 on-demand 服务器选择加载器工具名（sanitize + 冲突回退 + 数字后缀）。"""
    existing = existing_names or set()
    base = _sanitize_mcp_tool_name(f"mcp_{server_name}_load_tools")
    if base not in existing:
        return base
    fallback = _sanitize_mcp_tool_name(f"mcp_{server_name}_load_mcp_tools")
    if fallback not in existing:
        return fallback
    suffix = 2
    while True:
        candidate = _sanitize_mcp_tool_name(f"mcp_{server_name}_load_mcp_tools_{suffix}")
        if candidate not in existing:
            logger.warning(
                f"[MCP] 服务器 {server_name} 加载器工具名冲突，回退为 {candidate}"
            )
            return candidate
        suffix += 1


def summarize_description(text: str, limit: int) -> str:
    """描述首行折叠空白并按 limit 字符截断（加省略号）；无描述返回空串。"""
    raw = str(text or "").strip()
    if not raw:
        return ""
    first = ""
    for line in raw.splitlines():
        if line.strip():
            first = line.strip()
            break
    folded = " ".join(first.split())
    if not folded:
        return ""
    if len(folded) <= limit:
        return folded
    return folded[:limit].rstrip() + "…"


def _catalog_description(wrapper: Any) -> str:
    """取 MCP 工具原始描述（不含 wrapper 追加的 read_tool_result 提示）。"""
    desc = getattr(wrapper, "_original_description", None)
    if desc is None:
        desc = getattr(wrapper, "description", "") or ""
    return str(desc)


def render_mcp_catalog(
    servers: dict[str, list[Any]],
    loader_names: dict[str, str],
    *,
    max_bytes: int | None = None,
) -> str:
    """渲染 on-demand 服务器目录（按 server/工具名排序，UTF-8 预算降级）。

    降级顺序：完整摘要（160 字）→ 最短摘要（只压摘要）→ 只留工具名；名字清单
    本身仍超预算时完整保留并告警（软上限）。
    """
    if max_bytes is None:
        max_bytes = MCP_CATALOG_MAX_BYTES
    server_names = sorted(servers)
    if not server_names:
        return ""

    def build(mode: str) -> str:
        lines: list[str] = ["## MCP Servers (On-Demand)"]
        for server_name in server_names:
            wrappers = sorted(
                list(servers.get(server_name) or []),
                key=lambda w: str(getattr(w, "_tool_name", "") or getattr(w, "name", "")),
            )
            loader = loader_names.get(server_name) or _sanitize_mcp_tool_name(
                f"mcp_{server_name}_load_tools"
            )
            lines.append("")
            lines.append(f"### {server_name}")
            lines.append(
                f"Load tools from this server with `{loader}` "
                "(pass raw tool names in `tools`) before calling them."
            )
            for wrapper in wrappers:
                raw = str(getattr(wrapper, "_tool_name", "") or getattr(wrapper, "name", ""))
                summary = ""
                if mode != "names":
                    limit = (
                        MCP_CATALOG_SUMMARY_MAX_CHARS
                        if mode == "full"
                        else MCP_CATALOG_SHORT_SUMMARY_CHARS
                    )
                    summary = summarize_description(_catalog_description(wrapper), limit)
                if summary:
                    lines.append(f"- {raw}: {summary}")
                else:
                    lines.append(f"- {raw}")
        return "\n".join(lines)

    text = build("full")
    for mode in ("short", "names"):
        if len(text.encode("utf-8")) <= max_bytes:
            return text
        text = build(mode)
    if len(text.encode("utf-8")) <= max_bytes:
        return text
    logger.warning(
        f"[MCP] mcp_catalog 工具名清单超过预算（{len(text.encode('utf-8'))} > {max_bytes} 字节），"
        "按完整名字输出"
    )
    return text


class MCPLoadToolsTool(Tool):
    """把 on-demand MCP 服务器工具加载进当前 runner 的常驻加载器工具。"""

    def __init__(
        self,
        *,
        server_name: str,
        loader_name: str,
        on_load: Callable[[str, list[str]], ToolResult],
        cwd: str = ".",
        workspace_uuid: str = "",
        session=None,
        permission_store=None,
        permission_rules=None,
        permission_policy=None,
        **_kwargs,
    ):
        super().__init__(
            cwd=cwd,
            workspace_uuid=workspace_uuid,
            session=session,
            permission_store=permission_store,
            permission_rules=permission_rules,
            permission_policy=permission_policy,
        )
        self.server_name = server_name
        self.name = loader_name
        self.on_load = on_load
        self.description = (
            f"Load tools from the on-demand MCP server '{server_name}'. "
            "Pass raw MCP tool names listed under this server in the MCP catalog "
            "(system prompt). All requested names are validated together; if any "
            "name is unknown, nothing is loaded. Loaded tools are available in the "
            "next request. Returns which tools were loaded and which were already loaded."
        )
        self.parameters = {
            "type": "object",
            "properties": {
                "tools": {
                    "type": "array",
                    "items": {"type": "string"},
                    "description": (
                        f"Raw MCP tool names from server '{server_name}' "
                        "(exactly as listed in the MCP catalog)."
                    ),
                },
            },
            "required": ["tools"],
        }

    def execute(self, tools: Any = None, **kwargs) -> ToolResult:
        if tools is None:
            return ToolResult("Error: tools is required", error=True)
        if not isinstance(tools, list):
            return ToolResult("Error: tools must be an array of strings", error=True)
        names: list[str] = []
        seen: set[str] = set()
        for item in tools:
            if not isinstance(item, str) or not item.strip():
                return ToolResult(
                    "Error: tools must be a non-empty array of non-empty strings",
                    error=True,
                )
            name = item.strip()
            if name not in seen:
                seen.add(name)
                names.append(name)
        if not names:
            return ToolResult("Error: tools must not be empty", error=True)
        if self.on_load is None:
            return ToolResult(
                f"Error: MCP loader for server '{self.server_name}' is not wired",
                error=True,
            )
        return self.on_load(self.server_name, names)
