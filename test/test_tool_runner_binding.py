"""工具 runtime 绑定 / permission_gated 推导 / 分离输出属性测试。"""

from __future__ import annotations

from core.tools.base import Tool, bind_turn_runtime
from core.tools.call_context import (
    ToolCallContext,
    reset_current_tool_call,
    set_current_tool_call,
)


class _DummyTool(Tool):
    name = "dummy"

    def execute(self, **kwargs):
        return None


def test_bind_turn_runtime_sets_attrs_and_gate_passes_them():
    tool = _DummyTool(cwd=".")
    rt = object()
    irt = object()
    bind_turn_runtime(tool, approval_runtime=rt, interaction_runtime=irt)
    assert tool.approval_runtime is rt
    assert tool.interaction_runtime is irt
    gate = tool._gate()
    assert gate.approval_runtime is rt


def test_output_properties_use_context_when_isolated():
    tool = _DummyTool(cwd=".")
    tool.output_file = "/legacy.txt"
    tool.on_output = lambda *a: None
    assert tool.output_file == "/legacy.txt"
    cb = lambda *a: None
    ctx = ToolCallContext(tool_name="dummy", isolate_output=True)
    ctx.set_output("/new.txt", cb)
    token = set_current_tool_call(ctx)
    try:
        assert tool.output_file == "/new.txt"
        assert tool.on_output is cb
        tool.output_file = "/changed.txt"
        assert ctx.output_file == "/changed.txt"
        assert tool._output_file == "/legacy.txt"
    finally:
        reset_current_tool_call(token)
    assert tool.output_file == "/legacy.txt"


def test_registry_create_tools_derives_permission_gated_from_spec():
    from core.config import load_config
    from core.role_config import load_role
    from core.tools.registry import create_tools

    cfg = load_config()
    role = load_role("master", cfg)
    tools = create_tools(role, cwd=".", config=cfg)
    by_name = {t.name: t for t in tools}
    # 已知有门工具（若该环境未裁掉）应为 True；非门工具为 False
    if "write" in by_name:
        assert by_name["write"].permission_gated is True
    if "read" in by_name:
        assert by_name["read"].permission_gated is True
    if "ask_user" in by_name:
        assert by_name["ask_user"].suspends_before_execution is True
    if "clock" in by_name:
        assert by_name["clock"].permission_gated is False
