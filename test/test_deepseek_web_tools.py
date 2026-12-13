"""DeepSeek 服务端联网工具（客户端包装）测试。"""

from __future__ import annotations

import types

import pytest

from core.config import ResolvedModel
from core.llm import LLMResponse, ServerBlock, TextBlock
from core.llm.anthropic import AnthropicAdapter
from core.llm.deepseek_capabilities import (
    is_deepseek_model,
    is_unsupported,
    mark_unsupported,
    reset_unsupported_cache,
    tools_visible,
)
from core.tools import deepseek_web as dw
from core.tools.deepseek_web import DeepSeekReadUrlTool, DeepSeekWebSearchTool


def _model(
    name: str = "va/deepseek-v4.1-flash",
    protocol: str = "anthropic",
    backend: str = "litellm",
    base_url: str = "http://localhost:4000",
) -> ResolvedModel:
    return ResolvedModel(
        name=name,
        protocol=protocol,
        api_key="test-key",
        base_url=base_url,
        backend=backend,
    )


class _FakeClient:
    """记录请求参数的假 LLMClient。"""

    def __init__(self, response: LLMResponse | None = None, exc: BaseException | None = None):
        self.response = response
        self.exc = exc
        self.calls: list[dict] = []
        self.model_config: ResolvedModel | None = None
        self.closed = False

    def chat(self, **kwargs) -> LLMResponse:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        assert self.response is not None
        return self.response

    def close(self) -> None:
        self.closed = True


class _HTTPLikeError(Exception):
    """模拟 httpx.HTTPStatusError：错误文本在 response.text 里。"""

    def __init__(self, text: str):
        super().__init__("HTTP 400")
        self.response = types.SimpleNamespace(text=text)


@pytest.fixture(autouse=True)
def _clean_capability_cache():
    reset_unsupported_cache()
    yield
    reset_unsupported_cache()


@pytest.fixture
def install_client(monkeypatch):
    """安装假 client 工厂，返回 (client, factory)。"""

    def _install(response=None, exc=None):
        client = _FakeClient(response, exc)

        def factory(config):
            client.model_config = config
            return client

        monkeypatch.setattr(dw, "create_llm_client", factory)
        return client

    return _install


def _search_response(*items: dict, text: str = "summary") -> LLMResponse:
    return LLMResponse(
        content=[
            ServerBlock(raw={
                "type": "web_search_tool_result",
                "tool_use_id": "srvtoolu_1",
                "content": list(items),
            }),
            TextBlock(text=text),
        ]
    )


# ========== 能力判定 ==========

class TestCapabilities:
    def test_is_deepseek_model_by_name(self):
        assert is_deepseek_model(_model(name="va/deepseek-v4.1-flash"))

    def test_is_deepseek_model_by_backend(self):
        assert is_deepseek_model(_model(name="custom-alias", backend="deepseek"))

    def test_is_deepseek_model_by_host(self):
        assert is_deepseek_model(
            _model(name="whatever", backend="custom", base_url="https://api.deepseek.com/anthropic")
        )

    def test_not_deepseek(self):
        assert not is_deepseek_model(_model(name="va/glm-5.3-flash"))

    def test_tools_visible_requires_anthropic(self):
        assert not tools_visible(_model(protocol="openai"))
        assert tools_visible(_model())

    def test_mark_unsupported_disables_model(self):
        model = _model()
        assert tools_visible(model)
        mark_unsupported(model.name)
        assert is_unsupported(model.name)
        assert not tools_visible(model)
        # 其他模型不受影响
        assert tools_visible(_model(name="va/deepseek-v4.1-flash-2"))

    def test_unsupported_cache_expires(self, monkeypatch):
        """禁用带 TTL：到期后重新可见（上游可能随时段/网关切换恢复）。"""
        import core.llm.deepseek_capabilities as dc

        clock = [1000.0]
        monkeypatch.setattr(dc, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
        model = _model()
        mark_unsupported(model.name)
        assert not tools_visible(model)
        clock[0] += dc._DISABLED_TTL_SECONDS + 1
        assert tools_visible(model)
        assert not is_unsupported(model.name)


# ========== 搜索工具 ==========

class TestWebSearchTool:
    def test_formats_results_and_untrusted_wrapper(self, install_client):
        client = install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example", "snippet": "sa"},
            {"type": "web_search_result", "title": "B", "url": "https://b.example", "snippet": "sb"},
        ))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="hello")

        assert not result.error
        assert "Search results for: hello" in result.output
        assert "https://a.example" in result.output
        assert "sb" in result.output
        assert "Summary (server-side; may cite pages not listed above):\nsummary" in result.output
        assert dw.UNTRUSTED_DATA_BEGIN in result.output and dw.UNTRUSTED_DATA_END in result.output

        call = client.calls[0]
        assert call["tools"] == [{"type": "deepseek_web_search", "name": "deepseek_web_search"}]
        # 输出上限交给 client（模型 max_output_tokens），工具不再单独设上限
        assert "max_tokens" not in call
        # 辅助调用固定关闭思考
        assert client.model_config is not None and client.model_config.reasoning == "off"
        assert client.closed

    def test_dedupes_urls_and_caps_snippet(self, install_client):
        install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example", "snippet": "x" * 600},
            {"type": "web_search_result", "title": "A2", "url": "https://a.example", "snippet": "dup"},
        ))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.output.count("https://a.example") == 1
        assert "x" * 600 not in result.output
        assert "..." in result.output

    def test_text_only_response_is_error(self, install_client):
        # 没有结构化结果块 = 上游没执行服务端工具，模型自述不能算成功
        install_client(LLMResponse(content=[TextBlock(text="I have no search tool here")]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "did not invoke the server-side search" in result.output

    def test_invoked_without_result_is_error(self, install_client):
        # 调了工具但没拿到结构化结果（截断/上游失败），与「没调用」区分文案
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "server_tool_use", "id": "s1", "name": "deepseek_web_search"}),
            TextBlock(text="searching..."),
        ]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "started the search but no structured result" in result.output

    def test_zero_hits_summary_labeled_as_answer(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}),
            TextBlock(text="no results found"),
        ]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert not result.error
        assert "Assistant answer without search results:\nno results found" in result.output

    def test_truncated_summary_is_marked(self, install_client):
        install_client(LLMResponse(
            content=[
                ServerBlock(raw={
                    "type": "web_search_tool_result",
                    "tool_use_id": "s1",
                    "content": [{"type": "web_search_result", "title": "A", "url": "https://a.example"}],
                }),
                TextBlock(text="cut in the middle of a sente"),
            ],
            stop_reason="max_tokens",
        ))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert "[summary truncated by server-side output limit]" in result.output

    def test_overlong_summary_capped_before_returning(self, install_client):
        """输出上限交给模型后，摘要回传主对话前按字符数收口。"""
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_search_tool_result",
                "tool_use_id": "s1",
                "content": [{"type": "web_search_result", "title": "A", "url": "https://a.example"}],
            }),
            TextBlock(text="冗长摘要" * 2000),
        ]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        summary = result.output.split("Summary (server-side; may cite pages not listed above):\n", 1)[1]
        # 摘要被截断到上限附近（外层还包着不可信数据标记，所以只比长度量级）
        assert "冗长摘要" * 2000 not in result.output
        assert "[summary truncated]" in summary
        assert len(summary) < tool.max_summary_chars + 200

    def test_empty_response_is_error(self, install_client):
        install_client(LLMResponse(content=[]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error

    def test_error_object_in_content(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_search_tool_result",
                "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"},
            }),
        ]))
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "unavailable" in result.output

    def test_requires_query(self):
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model())
        assert tool.execute(query="  ").error

    def test_non_deepseek_model_hidden(self):
        tool = DeepSeekWebSearchTool(model_provider=lambda: _model(name="va/glm-5.3-flash"))
        result = tool.execute(query="q")
        assert result.error
        assert "not available" in result.output

    def test_capability_missing_marks_model_and_calls_handler(self, install_client):
        handler_calls = []
        install_client(exc=_HTTPLikeError(
            '{"error":{"message":"The parameter tools[i].type ... unsupported server tool deepseek_web_search"}}'
        ))
        model = _model()
        tool = DeepSeekWebSearchTool(
            model_provider=lambda: model,
            capability_missing_handler=lambda: handler_calls.append(1),
        )

        result = tool.execute(query="q")

        assert result.error
        assert model.name in result.output
        assert is_unsupported(model.name)
        assert handler_calls == [1]

    def test_access_denied_also_marks_capability_missing(self, install_client):
        install_client(exc=_HTTPLikeError("Access denied for web search. Please go to ..."))
        model = _model(name="va/deepseek-v4-flash")
        tool = DeepSeekWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert is_unsupported(model.name)

    def test_generic_error_does_not_mark_capability(self, install_client):
        install_client(exc=_HTTPLikeError("network unreachable"))
        model = _model()
        tool = DeepSeekWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert not is_unsupported(model.name)

    def test_gateway_no_fallback_is_translated_without_disabling(self, install_client):
        """网关侧 fallback 缺失：翻译成配置问题，不标记 mark_unsupported。"""
        install_client(exc=_HTTPLikeError(
            "HTTP 400 No fallback model group found for lookup_groups=deepseek-v4.1"
        ))
        model = _model()
        tool = DeepSeekWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert "fallback" in result.output.lower()
        assert "gateway" in result.output.lower()
        assert not is_unsupported(model.name)


# ========== 读链接工具 ==========

class TestReadUrlTool:
    def test_formats_fetch_result(self, install_client):
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "srvtoolu_rl",
                "kind": "read_link",
                "signature": "sig",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {"type": "document", "title": "Example Domain", "source": {"data": ""}},
                    "published_at": None,
                },
            }),
            TextBlock(text="This is an example page."),
        ]))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example Domain" in result.output
        assert "This is an example page." in result.output
        call = client.calls[0]
        assert call["tools"] == [{"type": "deepseek_read_url", "name": "deepseek_read_url"}]
        # 用户消息显式点名工具，避免模型按既有知识直接作答
        assert "deepseek_read_url" in call["messages"][0].content

    def test_invalid_url_rejected(self):
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())
        assert tool.execute(url="not-a-url").error
        assert tool.execute(url="ftp://example.com/x").error

    def test_no_content_is_error(self, install_client):
        install_client(LLMResponse(content=[]))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error

    def test_text_only_response_is_error(self, install_client):
        # 模型自述“工具不可用、我读不到”但没有 web_fetch_tool_result，不能当成功
        install_client(LLMResponse(content=[
            TextBlock(text="I can't read that page for you here."),
        ]))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "instead of starting the server-side fetch" in result.output
        assert "does not prove the page is unreachable" in result.output

    def test_invoked_without_fetch_result_is_error(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "server_tool_use", "id": "s1", "name": "deepseek_read_url"}),
            TextBlock(text="reading..."),
        ]))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "fetch was started but the endpoint returned no structured" in result.output

    def test_error_code_gets_hint(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "s1",
                "content": {"type": "web_fetch_tool_result_error", "error_code": "url_not_accessible"},
            }),
        ]))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "url_not_accessible" in result.output
        assert "unreachable from its network" in result.output

    def test_truncated_summary_is_marked(self, install_client):
        install_client(LLMResponse(
            content=[
                ServerBlock(raw={
                    "type": "web_fetch_tool_result",
                    "tool_use_id": "s1",
                    "content": {
                        "type": "web_fetch_result",
                        "url": "https://example.com",
                        "content": {"type": "document", "title": "Example", "source": {"data": ""}},
                    },
                }),
                TextBlock(text="cut in the middle of a sente"),
            ],
            stop_reason="max_tokens",
        ))
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert "[summary truncated by server-side output limit]" in result.output

    def test_local_or_credential_url_rejected(self):
        tool = DeepSeekReadUrlTool(model_provider=lambda: _model())
        for url in (
            "https://user:pass@example.com/",
            "http://127.0.0.1:8080/",
            "http://localhost/",
            "http://[::1]/",
            "http://169.254.169.254/latest/meta-data/",
            "http://192.168.1.1/",
        ):
            result = tool.execute(url=url)
            assert result.error, url


# ========== Adapter 解析 ==========

class TestServerBlockParsing:
    @pytest.fixture
    def adapter(self):
        return AnthropicAdapter(_model())

    def test_parse_response_server_blocks(self, adapter):
        blocks, stop, _ = adapter.parse_response({
            "content": [
                {"type": "thinking", "thinking": "t", "signature": "s"},
                {"type": "server_tool_use", "id": "s1", "name": "deepseek_web_search"},
                {"type": "web_search_tool_result", "tool_use_id": "s1", "content": []},
                {"type": "web_fetch_tool_result", "tool_use_id": "s2", "content": {}, "signature": "sig"},
                {"type": "text", "text": "done"},
            ],
            "stop_reason": "end_turn",
            "usage": {"input_tokens": 1, "output_tokens": 2},
        })
        assert [type(b).__name__ for b in blocks] == [
            "ReasoningBlock", "ServerBlock", "ServerBlock", "ServerBlock", "TextBlock",
        ]
        assert blocks[1].raw["name"] == "deepseek_web_search"
        assert blocks[3].raw["signature"] == "sig"
        assert stop == "end_turn"

    def test_server_block_roundtrip(self):
        from core.llm.types import block_from_dict, block_to_dict

        raw = {"type": "web_fetch_tool_result", "tool_use_id": "x", "signature": "sig",
               "content": {"type": "web_fetch_result", "url": "https://e"}}
        assert block_to_dict(block_from_dict(raw)) == raw

    def test_server_tool_schema_not_cache_controlled(self, adapter):
        """服务端工具声明不贴 cache_control（否则端点可能静默忽略该工具）。"""
        from core.llm import Message

        tools = [{"type": "deepseek_web_search", "name": "deepseek_web_search"}]
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=tools,
            model="va/deepseek-v4.1-flash",
            max_tokens=100,
        )
        assert "cache_control" not in body["tools"][0]

    def test_normal_tool_still_cache_controlled_when_mixed(self, adapter):
        from core.llm import Message

        tools = [
            {"type": "deepseek_web_search", "name": "deepseek_web_search"},
            {"name": "read", "description": "Read", "input_schema": {"type": "object", "properties": {}}},
        ]
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=tools,
            model="va/deepseek-v4.1-flash",
            max_tokens=100,
        )
        assert "cache_control" not in body["tools"][0]
        assert body["tools"][1]["cache_control"] == {"type": "ephemeral"}


# ========== Runner 可见性 ==========

class TestRunnerVisibility:
    def _runner(self, model):
        from core.session.session_runner import SessionRunner

        runner = object.__new__(SessionRunner)
        runner.tools = [
            DeepSeekWebSearchTool(),
            DeepSeekReadUrlTool(),
            types.SimpleNamespace(name="read"),
        ]
        runner.model = model
        runner._turn_interface = "web"
        return runner

    def test_deepseek_model_exposes_tools(self):
        runner = self._runner(_model())
        names = [t.name for t in runner._eligible_tools()]
        assert "deepseek_web_search" in names
        assert "deepseek_read_url" in names

    def test_non_deepseek_model_hides_tools(self):
        runner = self._runner(_model(name="va/glm-5.3-flash"))
        names = [t.name for t in runner._eligible_tools()]
        assert "deepseek_web_search" not in names
        assert "deepseek_read_url" not in names

    def test_unsupported_model_hides_tools(self):
        model = _model(name="va/deepseek-v4-flash")
        mark_unsupported(model.name)
        runner = self._runner(model)
        names = [t.name for t in runner._eligible_tools()]
        assert "deepseek_web_search" not in names
