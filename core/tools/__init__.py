"""Tool registry 的公共入口（惰性装配）。

本包初始化时**不导入任何子模块**：``core.security.tool_gate`` 需要
``core.tools.result`` 的 ``ToolResult`` 载体，而任何 ``import core.tools.x``
都会先执行本文件。若这里即时拉起 ``registry``（进而拉起全部工具与 ``base``），
``tool_gate`` 就会因「从半初始化的模块取 ToolGate」而导入失败。

改为 PEP 562 模块级 ``__getattr__``：第一次取 ``create_tools`` 等符号时才导入
``registry`` 并登记需要重依赖的 ``AgentTool``。登记写在这里而不是 registry，
是因为 registry 顶层导入 ``tools.agent`` 会成环（agent → session_runner →
loop → ... → registry）。registry 本身已改为声明表（``TOOL_SPECS``）惰性导入，
所以这里登记只是补一个「不能写进声明表」的工具。
"""

from __future__ import annotations

from typing import Any

_LAZY = {
    "Config": "core.config",
    "Tool": "core.tools.base",
    "ToolResult": "core.tools.result",
    "TOOL_REGISTRY": "core.tools.registry",
    "create_tools": "core.tools.registry",
    "get_tool_by_name": "core.tools.registry",
    "register_tool": "core.tools.registry",
    "tool_factory": "core.tools.registry",
}

__all__ = sorted(_LAZY)

_REGISTRY_READY = False


def _ensure_registry() -> None:
    """导入 registry，并登记它因循环依赖不能自己导入的工具。"""
    global _REGISTRY_READY
    if _REGISTRY_READY:
        return
    from core.tools.agent import AgentTool
    from core.tools.registry import register_tool, tool_factory

    register_tool(AgentTool, tool_factory(AgentTool, needs_config=True, needs_permission=True))
    _REGISTRY_READY = True


def __getattr__(name: str) -> Any:
    module = _LAZY.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    if module == "core.tools.registry":
        _ensure_registry()
    from importlib import import_module

    return getattr(import_module(module), name)


def __dir__() -> list[str]:
    return sorted(_LAZY)
