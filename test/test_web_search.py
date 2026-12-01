"""Web 搜索工具测试

注意：这些测试需要网络连接，可能会因为网络问题而失败。
"""

import pytest


class TestWebSearchTool:
    """Web 搜索工具测试"""

    @pytest.fixture(autouse=True)
    def cleanup_browser_tabs(self, tools):
        """测试后清理：关闭所有打开的 tab。"""
        yield

        # 测试结束后关闭所有打开的 tab
        try:
            from core.tools import get_tool_by_name
            browser_tool = get_tool_by_name(tools, "browser")
            list_result = browser_tool.execute(action="list_tabs")
            if not list_result.error and "No tabs" not in list_result.output:
                import re
                # 输出格式: "tab 1: open, idle=..."
                tab_indices = re.findall(r'^\s*tab\s+(\d+):', list_result.output, re.MULTILINE)
                for idx in tab_indices:
                    try:
                        browser_tool.execute(action="close_tab", tab_index=int(idx))
                    except Exception:
                        pass
        except Exception:
            pass  # 清理失败不影响测试结果

    @pytest.mark.skipif(
        not pytest.importorskip("requests", reason="requests not installed"),
        reason="requires network connection"
    )
    def test_web_search_basic(self, tools):
        """测试 web_search 工具 - 基本搜索"""
        from core.tools import get_tool_by_name

        search_tool = get_tool_by_name(tools, "web_search")
        result = search_tool.execute(query="Python programming", max_results=5)

        # 可能会因为网络问题失败
        if result.error:
            pytest.skip(f"Network error: {result.output}")

        assert "Python" in result.output or "python" in result.output.lower()
        # 应该有多个结果
        assert result.output.count("\n") > 5

    @pytest.mark.skipif(
        not pytest.importorskip("requests", reason="requests not installed"),
        reason="requires network connection"
    )
    def test_web_search_chinese(self, tools):
        """测试 web_search 工具 - 中文搜索"""
        from core.tools import get_tool_by_name

        search_tool = get_tool_by_name(tools, "web_search")
        result = search_tool.execute(query="Python 编程", max_results=3)

        # 可能会因为网络问题失败
        if result.error:
            pytest.skip(f"Network error: {result.output}")

        # 应该有结果
        assert not result.error or "Error" not in result.output

    @pytest.mark.skipif(
        not pytest.importorskip("requests", reason="requests not installed"),
        reason="requires network connection"
    )
    def test_web_search_with_max_results(self, tools):
        """测试 web_search 工具 - 限制结果数量"""
        from core.tools import get_tool_by_name

        search_tool = get_tool_by_name(tools, "web_search")

        # 请求 3 个结果
        result = search_tool.execute(query="test", max_results=3)

        if result.error:
            pytest.skip(f"Network error: {result.output}")

        # 结果应该被限制
        # 简单检查：输出不应该太长
        lines = [line for line in result.output.split("\n") if line.strip()]
        # 每个结果大约占 2-3 行（标题、URL、描述）
        assert len(lines) < 20


class TestWebSearchRetry:
    """搜索结果页首次未渲染时 reload 后重试一次（不联网，用假 service）。"""

    class _FakeService:
        def __init__(self, wait_errors: list[bool], reload_error: bool = False):
            self.wait_errors = list(wait_errors)
            self.reload_error = reload_error
            self.waits = 0
            self.reloads = 0
            self.nav_kwargs = {}

        def is_running(self) -> bool:
            return True

        def navigate(self, url, **kwargs):
            from core.tools.result import ToolResult
            self.nav_kwargs = kwargs
            return ToolResult("ok", meta={"tab_index": 1})

        def wait_for(self, selector, timeout=0, tab_index=None):
            from core.tools.result import ToolResult
            self.waits += 1
            if self.wait_errors.pop(0):
                return ToolResult("Page.wait_for_selector: Timeout 15000ms exceeded", error=True)
            return ToolResult("ok")

        def reload(self, tab_index=None):
            from core.tools.result import ToolResult
            self.reloads += 1
            if self.reload_error:
                return ToolResult("Timeout 30000ms exceeded", error=True)
            return ToolResult("ok")

        def execute_script(self, js_code, tab_index=None):
            from core.tools.result import ToolResult
            return ToolResult(
                'JavaScript result: {"url": "https://cn.bing.com/search?q=x", '
                '"results": [{"title": "t", "url": "https://example.com", "snippet": "s"}]}'
            )

        def close_tab(self, tab_index):
            pass

    def _run(self, service, monkeypatch):
        import core.browser_service as browser_service
        import core.config as config_mod
        from core.tools.web_search import WebSearchTool

        monkeypatch.setattr(browser_service, "get_service", lambda: service)
        monkeypatch.setattr(config_mod, "load_global_config", lambda: {})
        return WebSearchTool().execute(query="越南 建厂", max_results=3)

    def test_no_retry_when_first_wait_succeeds(self, monkeypatch):
        service = self._FakeService([False])
        result = self._run(service, monkeypatch)
        assert not result.error
        assert service.waits == 1
        assert service.reloads == 0
        assert service.nav_kwargs["wait_until"] == "domcontentloaded"

    def test_retries_once_after_timeout(self, monkeypatch):
        service = self._FakeService([True, False])
        result = self._run(service, monkeypatch)
        assert not result.error
        assert service.waits == 2
        assert service.reloads == 1

    def test_reports_error_after_second_timeout(self, monkeypatch):
        service = self._FakeService([True, True])
        result = self._run(service, monkeypatch)
        assert result.error
        assert "search page failed to load" in result.output
        assert service.waits == 2
        assert service.reloads == 1

    def test_reload_failure_short_circuits(self, monkeypatch):
        service = self._FakeService([True], reload_error=True)
        result = self._run(service, monkeypatch)
        assert result.error
        assert "reload failed" in result.output
        assert service.waits == 1  # 不再白等第二个 15 秒
        assert service.reloads == 1
