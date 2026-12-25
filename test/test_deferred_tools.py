"""Tests for deferred tool loading + tool_search 机制。

验证：
- master 角色的 active/deferred 工具分离
- tool_schemas 仅包含 active 工具
- _activate_tools 正确迁移并重建 tool_schemas
- ToolSearchTool.execute() 搜索并激活延迟工具（select:/关键词/组查询）
- _execute_tool override 安全网：未加载的 deferred 工具直接调用被拒绝并提示搜索
- worker 有 deferred_tools（核心常驻外全部延迟），lite 无 deferred_tools
- system prompt 的 Deferred Tools 段只列工具名
"""

from unittest.mock import MagicMock, patch

from core.prompt.prompt_sections import _build_deferred_tools_section
from core.role_config import load_role
from core.session.session_runner import SessionRunner
from core.tools import get_tool_by_name
from core.tools.browser import BROWSER_TOOL_CLASSES
from core.tools.tool_search import ToolSearchTool

BROWSER_NAMES = {cls.name for cls in BROWSER_TOOL_CLASSES}


def _make_mock_config():
    config = MagicMock()
    config.model = MagicMock()
    config.system.max_iterations = 200
    return config


def _make_master_runner():
    """构造 master Agent，使用真实工具实例化（但 mock LLM client）。"""
    config = _make_mock_config()
    with patch("core.session.session_runner.create_llm_client") as mock_client:
        mock_client.return_value = MagicMock()
        return SessionRunner(config, role="master")


class TestDeferredToolSplit:
    """master 角色的 active/deferred 工具分离。"""

    def test_master_has_deferred_tools(self):
        """master 角色声明了 deferred_tools：除核心常驻外全部延迟。"""
        role_cfg = load_role("master")
        residents = {
            "read", "write", "edit", "bash", "glob", "grep", "agent", "skill",
            "memory", "todo_write", "read_tool_result", "tool_search", "ask_user",
            "send_user_file",
        }
        assert set(role_cfg.deferred_tools) == set(role_cfg.tools) - residents
        assert "browser_navigate" in role_cfg.deferred_tools
        assert "latex" in role_cfg.deferred_tools
        assert "cron" in role_cfg.deferred_tools
        for name in residents:
            assert name not in role_cfg.deferred_tools

    def test_tool_search_is_core(self):
        """tool_search 在 tools 列表中，不在 deferred_tools 中。"""
        role_cfg = load_role("master")
        assert "tool_search" in role_cfg.tools
        assert "tool_search" not in role_cfg.deferred_tools

    def test_tool_schemas_exclude_deferred(self):
        """tool_schemas 只包含 active 工具，不含 deferred。"""
        runner = _make_master_runner()
        schema_names = {s["name"] for s in runner.tool_schemas}

        # Deferred tools should NOT be in schemas
        for name in runner.role_cfg.deferred_tools:
            # todo 注册键映射到 todo_write 工具名
            tool_obj = get_tool_by_name(runner.tools, name)
            if tool_obj:
                assert tool_obj.name not in schema_names, (
                    f"deferred tool {name} (name={tool_obj.name}) should not be in tool_schemas"
                )

        # Core tools should be in schemas
        assert "tool_search" in schema_names
        assert "bash" in schema_names
        assert "read" in schema_names

    def test_active_tools_count(self):
        """active = total - deferred - 接口专属（默认不可见）。

        接口专属工具（如 QQ 的 send_user_file）默认**既不在 active 也不在 deferred**——
        放进 deferred 会被 tool_search 激活，模型就能在 Web 回合里把它调起来。
        详见 core/session_runner.py 的 INTERFACE_TOOLS。
        """
        runner = _make_master_runner()
        total = len(runner.tools)
        eligible = len(runner._eligible_tools())
        deferred = len(runner._deferred_tools)
        active = len(runner._active_tools)
        # 不可见工具 = 接口专属（非当前接口）+ 模型门控（如 DeepSeek 服务端工具）
        hidden = total - eligible
        assert active + deferred + hidden == total
        assert len(runner.tool_schemas) == active

    def test_interface_scoped_tools_visible_for_their_interface(self):
        """切到对应接口后，专属工具进入 active；切回则重新隐藏。"""
        runner = _make_master_runner()

        runner.set_turn_interface("qq")
        assert "send_user_file" in {t.name for t in runner._active_tools}
        assert len(runner._active_tools) + len(runner._deferred_tools) == len(runner._eligible_tools())

        runner.set_turn_interface(None)
        assert "send_user_file" not in {t.name for t in runner._active_tools}
        assert "send_user_file" not in {t.name for t in runner._deferred_tools}

    def test_all_tools_still_instantiated(self):
        """所有已加载工具（含 deferred）仍然实例化在 self.tools 中；可选工具 mail 无账号可缺席。"""
        runner = _make_master_runner()
        missing = [
            name for name in runner.role_cfg.deferred_tools
            if get_tool_by_name(runner.tools, name) is None
        ]
        assert set(missing) <= {"mail"}, f"deferred tools not instantiated: {missing}"
        assert get_tool_by_name(runner.tools, "browser_navigate") is not None


class TestActivateTools:
    """_activate_tools 迁移和重建。"""

    def test_activate_moves_tool(self):
        """激活一个 deferred 工具后，它移入 active 和 tool_schemas。"""
        runner = _make_master_runner()
        initial_active = len(runner._active_tools)
        initial_schemas = len(runner.tool_schemas)

        # browser_navigate 是 deferred 工具
        assert "browser_navigate" in runner._deferred_names

        runner._activate_tools(["browser_navigate"])

        assert "browser_navigate" not in runner._deferred_names
        assert len(runner._active_tools) == initial_active + 1
        assert len(runner.tool_schemas) == initial_schemas + 1

        schema_names = {s["name"] for s in runner.tool_schemas}
        assert "browser_navigate" in schema_names

    def test_activate_nonexistent_is_noop(self):
        """激活已 active 或不存在的工具，不报错。"""
        runner = _make_master_runner()
        initial_schemas = len(runner.tool_schemas)

        runner._activate_tools(["bash"])  # already active
        assert len(runner.tool_schemas) == initial_schemas

        runner._activate_tools(["nonexistent"])  # not a tool at all
        assert len(runner.tool_schemas) == initial_schemas

    def test_activate_updates_tool_search(self):
        """激活后 tool_search.deferred_tools 同步更新。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        assert ts is not None
        initial_deferred = len(ts.deferred_tools)

        runner._activate_tools(["browser_navigate"])

        assert len(ts.deferred_tools) == initial_deferred - 1


class TestToolSearchExecute:
    """ToolSearchTool.execute() 搜索和返回 schema。"""

    def test_search_by_name(self):
        """按工具名搜索返回完整 schema。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        assert isinstance(ts, ToolSearchTool)

        result = ts.execute(query="browser")
        assert not result.error
        assert "browser_navigate" in result.output
        assert "browser_observe" in result.output

    def test_search_activates_tool(self):
        """搜索后工具被激活。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        assert "browser_navigate" in runner._deferred_names

        ts.execute(query="browser")

        assert not (BROWSER_NAMES & runner._deferred_names)
        schema_names = {s["name"] for s in runner.tool_schemas}
        assert BROWSER_NAMES <= schema_names

    def test_search_no_match(self):
        """无匹配时返回可用列表。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="xyznonexistent")
        assert "No tools matched" in result.output
        assert "该工具可能已激活" in result.output

    def test_search_empty_query(self):
        """空 query 返回错误。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="")
        assert result.error

    def test_search_multiword_query(self):
        """多词查询按 token OR 匹配：'cron schedule' 命中 cron（任一关键词即可）。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="cron schedule")
        assert not result.error
        assert "cron" in result.output

    def test_search_multiword_name_tokens(self):
        """多词查询每个 token 都命中工具名：'pdf markdown' 命中 pdf2markdown。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="pdf markdown")
        assert not result.error
        assert "pdf2markdown" in result.output

    def test_search_multiword_hyphen_split(self):
        """带连字符的多词查询拆分后匹配：'message-bus' 命中 message_bus。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="message-bus")
        assert not result.error
        assert "message_bus" in result.output

    def test_search_multiword_or_semantics(self):
        """OR 语义：'cron browser' 命中任一关键词的工具（cron 与 browser 都在结果里）。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="cron browser")
        assert not result.error
        assert "cron" in result.output
        assert "browser_navigate" in result.output

    def test_search_multiword_prefers_more_matches(self):
        """命中更多关键词的工具排在单关键词工具前面。"""
        from core.tools.base import Tool

        class Alpha(Tool):
            name = "alpha"
            description = "alpha helper"
            parameters = {"type": "object", "properties": {}}

        class Beta(Tool):
            name = "beta"
            description = "beta helper"
            parameters = {"type": "object", "properties": {}}

        class Both(Tool):
            name = "both"
            description = "alpha beta helper"
            parameters = {"type": "object", "properties": {}}

        ts = ToolSearchTool()
        ts.deferred_tools = [Alpha(), Beta(), Both()]
        output = ts.execute(query="alpha beta").output
        assert output.index("### both") < output.index("### alpha")

    def test_search_by_chinese_alias(self):
        """中文别名命中：定时任务→cron、浏览器→browser、临时文件→temp。"""
        for query, expected in (("定时任务", "cron"), ("浏览器", "browser_navigate"), ("临时文件", "temp")):
            runner = _make_master_runner()
            ts = get_tool_by_name(runner.tools, "tool_search")
            result = ts.execute(query=query)
            assert not result.error, query
            assert expected in result.output, query

    def test_search_chinese_phrase_chunks(self):
        """中文长词按 2 字切块：新增提单 → 新增 + 提单。"""
        from core.tools.base import Tool

        class FakeTool(Tool):
            name = "mcp_kfb_create_require_input"
            description = "创建新增需求单/提单，写入一条新记录"
            parameters = {"type": "object", "properties": {}}

        ts = ToolSearchTool()
        ts.deferred_tools = [FakeTool()]
        result = ts.execute(query="新增提单")
        assert not result.error
        assert "mcp_kfb_create_require_input" in result.output

    def test_search_includes_already_active_tool(self):
        """已激活工具也可被搜索到，并标记 Already active。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        ts.execute(query="temp")
        assert "temp" not in runner._deferred_names

        result = ts.execute(query="临时文件")
        assert not result.error
        assert "temp" in result.output
        assert "Already active" in result.output

    def test_group_query_includes_browser_web_search(self):
        """浏览器组查询整组激活所有浏览器工具（含 browser_web_search）。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        result = ts.execute(query="browser")
        assert not result.error
        assert "browser_web_search" in result.output
        assert "browser_web_search" not in runner._deferred_names
        assert BROWSER_NAMES <= {s["name"] for s in runner.tool_schemas}

    def test_select_by_exact_name(self):
        """select:Name 精确加载并激活指定延迟工具。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        assert "temp" in runner._deferred_names

        result = ts.execute(query="select:temp")
        assert not result.error
        assert "temp" in result.output
        assert "temp" not in runner._deferred_names
        assert "temp" in {s["name"] for s in runner.tool_schemas}

    def test_select_multiple_and_prefix(self):
        """select:Name1,Name2 与 select:browser_* 按精确名/前缀加载。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="select:temp, clock")
        assert not result.error
        assert "temp" in result.output and "clock" in result.output
        assert "temp" not in runner._deferred_names
        assert "clock" not in runner._deferred_names

        result = ts.execute(query="select:browser_*")
        assert not result.error
        assert not (BROWSER_NAMES & runner._deferred_names)
        assert BROWSER_NAMES <= {s["name"] for s in runner.tool_schemas}

    def test_select_tolerates_repeated_prefix(self):
        """每个 token 容忍重复的 select: 前缀（select:a,select:b）。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")

        result = ts.execute(query="select:temp,select:clock,select:")
        assert not result.error
        assert "temp" in result.output and "clock" in result.output
        assert "Not found" not in result.output
        assert "temp" not in runner._deferred_names
        assert "clock" not in runner._deferred_names

    def test_select_unknown_name(self):
        """select: 未命中时返回 No tools matched 与建议/可用列表。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        result = ts.execute(query="select:tempX")
        assert "No tools matched" in result.output
        assert "Available tools" in result.output

    def test_select_partial_unknown(self):
        """select: 同时包含有效与无效名字时加载有效项并提示未找到项。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        result = ts.execute(query="select:temp, no_such_tool")
        assert not result.error
        assert "temp" in result.output
        assert "Not found: no_such_tool" in result.output
        assert "temp" not in runner._deferred_names

    def test_select_empty_query(self):
        """select: 后没有名字返回错误。"""
        runner = _make_master_runner()
        ts = get_tool_by_name(runner.tools, "tool_search")
        result = ts.execute(query="select:")
        assert result.error


class TestExecuteToolOverride:
    """_execute_tool override 安全网。"""

    def test_direct_call_rejected_without_tool_search(self):
        """未加载的 deferred 工具直接调用被拒绝并提示 tool_search，不自动激活。"""
        runner = _make_master_runner()
        assert "browser_navigate" in runner._deferred_names

        result = runner._execute_tool("browser_navigate", {"url": "about:blank"}, "test-id")

        assert result["is_error"] is True
        assert "deferred and not loaded" in result["content"]
        assert "select:browser_navigate" in result["content"]
        assert result["tool_use_id"] == "test-id"
        assert "browser_navigate" in runner._deferred_names


class TestDeferredToolsSection:
    """system prompt 中的 Deferred Tools 段。"""

    def test_deferred_section_content(self):
        """_build_deferred_tools_section 只列工具名，引导用 tool_search 加载。"""
        runner = _make_master_runner()
        section = _build_deferred_tools_section(runner._deferred_tools)

        assert "## Deferred Tools" in section
        assert "tool_search" in section  # 引导模型使用 tool_search
        assert "select:" in section
        # 延迟工具名称应出现在段中，且不附带描述摘要
        for tool in runner._deferred_tools:
            assert f"- {tool.name}" in section
        assert "—" not in section

    def test_system_prompt_has_deferred_section(self):
        """master 的 system prompt 包含 Deferred Tools 段。"""
        runner = _make_master_runner()
        parts = runner._build_system_prompt()
        prompt = "\n\n".join(parts) if isinstance(parts, list) else parts

        assert "## Deferred Tools" in prompt
        assert "tool_search" in prompt


class TestWorkerLiteDeferred:
    """worker 有 deferred_tools（非交互工具可延迟加载），lite 无。"""

    def test_worker_deferred_tools(self):
        """worker 的 deferred_tools 为除核心 12 个（含 memory、todo_write、read_tool_result）外的全部工具。"""
        role_cfg = load_role("worker")
        residents = {
            "read", "write", "edit", "bash", "glob", "grep", "agent", "skill",
            "memory", "todo_write", "read_tool_result", "tool_search",
        }
        assert set(role_cfg.deferred_tools) == set(role_cfg.tools) - residents
        assert "memory" not in role_cfg.deferred_tools
        assert BROWSER_NAMES <= set(role_cfg.deferred_tools)

    def test_lite_no_deferred_tools(self):
        """lite 的 deferred_tools 为空。"""
        role_cfg = load_role("lite")
        assert role_cfg.deferred_tools == []
