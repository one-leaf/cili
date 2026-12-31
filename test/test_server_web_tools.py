"""全局服务端联网工具（web_search / web_fetch）测试。"""

from __future__ import annotations

import types

import pytest

from core.config import ResolvedModel
from core.llm import LLMResponse, Message, ServerBlock, StreamChunk, TextBlock
from core.llm import server_web_capabilities as caps
from core.llm.anthropic import AnthropicAdapter
from core.llm.openai import OpenAIAdapter
from core.llm.openai_responses import OpenAIResponsesAdapter
from core.llm.server_web_capabilities import (
    ANTHROPIC_WEB_FETCH,
    ANTHROPIC_WEB_SEARCH,
    DEEPSEEK_ANTHROPIC,
    DEEPSEEK_CHAT,
    DEEPSEEK_RESPONSES,
    RESPONSES_WEB_SEARCH,
    TOOL_FETCH,
    TOOL_SEARCH,
    available_read_url_dialects,
    available_search_dialects,
    is_deepseek_model,
    is_unsupported,
    mark_unsupported,
    read_url_dialects,
    reset_unsupported_cache,
    search_dialects,
    tool_visible,
    visible_server_tools,
)
from core.tools import server_web as sw
from core.tools.server_web import ServerWebFetchTool, ServerWebSearchTool


def _model(
    name: str = "claude-sonnet-5-5",
    protocol: str = "anthropic",
    backend: str = "litellm",
    base_url: str = "http://localhost:4000",
    **kwargs,
) -> ResolvedModel:
    return ResolvedModel(
        name=name,
        protocol=protocol,
        api_key="test-key",
        base_url=base_url,
        backend=backend,
        **kwargs,
    )


def _deepseek_anthropic(**kwargs) -> ResolvedModel:
    return _model(name="ds/deepseek-flash", protocol="anthropic", **kwargs)


class _FakeClient:
    """记录请求参数的假 LLMClient；responses 可混合 LLMResponse 与异常。"""

    def __init__(self, responses=None, exc: BaseException | None = None):
        self.responses = list(responses or [])
        self.exc = exc
        self.calls: list[dict] = []
        self.model_config: ResolvedModel | None = None
        self.closed = False

    def chat(self, **kwargs) -> LLMResponse:
        self.calls.append(kwargs)
        if self.exc is not None:
            raise self.exc
        if not self.responses:
            raise AssertionError("fake client: no response remaining")
        item = self.responses.pop(0)
        if isinstance(item, BaseException):
            raise item
        return item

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

    def _install(response=None, responses=None, exc=None):
        items = responses if responses is not None else ([response] if response is not None else [])
        client = _FakeClient(items, exc)

        def factory(config):
            client.model_config = config
            return client

        monkeypatch.setattr(sw, "create_llm_client", factory)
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


def _server_call_response(call: dict, *, citations: list | None = None, text: str = "summary") -> LLMResponse:
    blocks: list = []
    if isinstance(call, list):
        for c in call:
            blocks.append(ServerBlock(raw={"type": "server_tool_call", **c}))
    else:
        blocks.append(ServerBlock(raw={"type": "server_tool_call", **call}))
    if citations:
        blocks.append(ServerBlock(raw={"type": "url_citations", "citations": citations}))
    if text:
        blocks.append(TextBlock(text=text))
    return LLMResponse(content=blocks)


# ========== 能力层 ==========

class TestCapabilities:
    def test_is_deepseek_model_by_name(self):
        assert is_deepseek_model(_model(name="va/deepseek-v4.1-flash"))
        assert is_deepseek_model(_model(name="deepseek-ai/DeepSeek-V4.1-Flash", protocol="openai"))

    def test_is_deepseek_model_by_backend(self):
        assert is_deepseek_model(_model(name="custom-alias", backend="deepseek"))

    def test_is_deepseek_model_by_host(self):
        assert is_deepseek_model(
            _model(name="whatever", backend="custom", base_url="https://api.deepseek.com/anthropic")
        )

    def test_not_deepseek(self):
        assert not is_deepseek_model(_model(name="va/glm-5.3-flash"))

    def test_needs_claude_code_marker(self):
        # 第三方网关 + Anthropic 原生方言 → 需要标记
        assert caps.needs_claude_code_marker(_model(), ANTHROPIC_WEB_SEARCH)
        assert caps.needs_claude_code_marker(_model(), ANTHROPIC_WEB_FETCH)
        # 官方 Anthropic / Bedrock / Vertex → 不需要
        for base_url in (
            "https://api.anthropic.com",
            "https://bedrock-runtime.us-east-1.amazonaws.com",
            "https://us-central1-aiplatform.googleapis.com",
        ):
            official = _model(base_url=base_url)
            assert caps.is_official_anthropic_host(official)
            assert not caps.needs_claude_code_marker(official, ANTHROPIC_WEB_SEARCH)
            assert not caps.needs_claude_code_marker(official, ANTHROPIC_WEB_FETCH)
        # 托管在 AWS API Gateway / 非 Vertex googleapis 的第三方网关仍是网关，需要标记
        for gateway_url in (
            "https://abc123.execute-api.us-east-1.amazonaws.com",
            "https://my-gateway.elb.amazonaws.com",
            "https://gateway.example.googleapis.com",
        ):
            gateway = _model(base_url=gateway_url)
            assert not caps.is_official_anthropic_host(gateway)
            assert caps.needs_claude_code_marker(gateway, ANTHROPIC_WEB_SEARCH)
        # 非 Anthropic 原生方言不加标记
        assert not caps.needs_claude_code_marker(_model(), DEEPSEEK_ANTHROPIC)
        assert not caps.needs_claude_code_marker(_model(), RESPONSES_WEB_SEARCH)

    def test_search_dialects_anthropic_non_deepseek(self):
        assert search_dialects(_model()) == [ANTHROPIC_WEB_SEARCH]
        assert read_url_dialects(_model()) == [ANTHROPIC_WEB_FETCH]

    def test_search_dialects_anthropic_deepseek_non_official(self):
        model = _deepseek_anthropic()
        assert search_dialects(model) == [ANTHROPIC_WEB_SEARCH, DEEPSEEK_ANTHROPIC]
        assert read_url_dialects(model) == [ANTHROPIC_WEB_FETCH, DEEPSEEK_ANTHROPIC]

    def test_search_dialects_anthropic_deepseek_official_host(self):
        model = _deepseek_anthropic(
            backend="deepseek", base_url="https://api.deepseek.com/anthropic"
        )
        assert search_dialects(model) == [DEEPSEEK_ANTHROPIC, ANTHROPIC_WEB_SEARCH]
        assert read_url_dialects(model) == [DEEPSEEK_ANTHROPIC, ANTHROPIC_WEB_FETCH]

    def test_search_dialects_anthropic_official_host_non_flash_deepseek(self):
        # 不按 deepseek-flash 精确收紧：官方 host 上其他 DeepSeek 模型也先试
        model = _model(name="deepseek-v4.1", backend="deepseek",
                       base_url="https://api.deepseek.com/anthropic")
        assert search_dialects(model) == [DEEPSEEK_ANTHROPIC, ANTHROPIC_WEB_SEARCH]

    def test_search_dialects_responses(self):
        assert search_dialects(_model(name="gpt-5.1", protocol="openai-responses")) == [
            RESPONSES_WEB_SEARCH
        ]
        assert read_url_dialects(_model(name="gpt-5.1", protocol="openai-responses")) == []
        deep = _model(name="deepseek-flash", protocol="openai-responses",
                      backend="deepseek", base_url="https://api.deepseek.com")
        assert search_dialects(deep) == [DEEPSEEK_RESPONSES, RESPONSES_WEB_SEARCH]
        assert read_url_dialects(deep) == [DEEPSEEK_RESPONSES]

    def test_search_dialects_chat(self):
        assert search_dialects(_model(name="gpt-4o", protocol="openai")) == []
        assert read_url_dialects(_model(name="gpt-4o", protocol="openai")) == []
        deep = _model(name="deepseek-ai/DeepSeek-V4.1-Flash", protocol="openai-compatible")
        assert search_dialects(deep) == [DEEPSEEK_CHAT]
        assert read_url_dialects(deep) == [DEEPSEEK_CHAT]

    def test_visible_server_tools_by_protocol_and_model(self):
        assert visible_server_tools(_model()) == {"web_search", "web_fetch"}
        assert visible_server_tools(_model(name="gpt-5.1", protocol="openai-responses")) == {
            "web_search"
        }
        deep_resp = _model(name="deepseek-flash", protocol="openai-responses")
        assert visible_server_tools(deep_resp) == {"web_search", "web_fetch"}
        assert visible_server_tools(_model(name="gpt-4o", protocol="openai")) == frozenset()
        deep_chat = _model(name="deepseek-flash", protocol="openai")
        assert visible_server_tools(deep_chat) == {"web_search", "web_fetch"}
        assert tool_visible("web_search", _model())
        assert tool_visible("web_fetch", _model())
        assert not tool_visible("web_fetch", _model(name="gpt-5.1", protocol="openai-responses"))
        assert not tool_visible("other", _model())

    def test_mark_unsupported_is_per_tool(self):
        model = _deepseek_anthropic()
        mark_unsupported(model.name, DEEPSEEK_ANTHROPIC, TOOL_SEARCH)
        # 搜索深度候选被禁用，但仍剩 Anthropic 候选；读页完全不受影响
        assert available_search_dialects(model) == [ANTHROPIC_WEB_SEARCH]
        assert available_read_url_dialects(model) == [ANTHROPIC_WEB_FETCH, DEEPSEEK_ANTHROPIC]
        assert tool_visible("web_search", model)
        assert tool_visible("web_fetch", model)
        # 再把剩余搜索候选也禁掉 → web_search 不可见，web_fetch 仍可见
        mark_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)
        assert not tool_visible("web_search", model)
        assert tool_visible("web_fetch", model)
        assert visible_server_tools(model) == frozenset({"web_fetch"})

    def test_unsupported_cache_expires(self, monkeypatch):
        """禁用带 TTL：到期后重新可见（上游可能随时段/网关切换恢复）。"""
        clock = [1000.0]
        monkeypatch.setattr(caps, "time", types.SimpleNamespace(monotonic=lambda: clock[0]))
        model = _model()
        mark_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)
        assert not tool_visible("web_search", model)
        clock[0] += caps._DISABLED_TTL_SECONDS + 1
        assert tool_visible("web_search", model)
        assert not is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)


# ========== 搜索工具 ==========

class TestWebSearchTool:
    def test_anthropic_dialect_formats_results(self, install_client):
        client = install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example", "snippet": "sa"},
            {"type": "web_search_result", "title": "B", "url": "https://b.example", "snippet": "sb"},
        ))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="hello")

        assert not result.error
        assert "Search results for: hello" in result.output
        assert "https://a.example" in result.output
        assert "sb" in result.output
        assert "Summary (server-side; may cite pages not listed above):\nsummary" in result.output
        assert sw.UNTRUSTED_DATA_BEGIN in result.output and sw.UNTRUSTED_DATA_END in result.output
        assert result.meta == {"num_results": 2}

        call = client.calls[0]
        assert call["tools"] == [{"type": "web_search_20250305", "name": "web_search"}]
        assert "include" not in call
        assert "max_tokens" not in call
        assert client.model_config is not None and client.model_config.reasoning == "off"
        assert client.closed

    def test_gateway_anthropic_request_adds_marker(self, install_client):
        client = install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example"},
        ))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert not result.error
        assert sw.CLAUDE_CODE_MARKER == "cc_entrypoint=cli;"
        assert client.calls[0]["system"] == [
            sw.CLAUDE_CODE_MARKER,
            tool._system_prompt(ANTHROPIC_WEB_SEARCH),
        ]

    def test_official_anthropic_request_has_no_marker(self, install_client):
        model = _model(base_url="https://api.anthropic.com")
        client = install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example"},
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert client.calls[0]["system"] == tool._system_prompt(ANTHROPIC_WEB_SEARCH)

    def test_deepseek_anthropic_dialect_wire(self, install_client):
        model = _deepseek_anthropic(
            backend="deepseek", base_url="https://api.deepseek.com/anthropic"
        )
        client = install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example"},
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert client.calls[0]["tools"] == [
            {"type": "deepseek_web_search", "name": "deepseek_web_search"}
        ]
        # DeepSeek 方言不属于 Anthropic 原生方言，不加 Claude Code 标记
        assert client.calls[0]["system"] == tool._system_prompt(DEEPSEEK_ANTHROPIC)

    def test_responses_non_deepseek_dialect(self, install_client):
        model = _model(name="gpt-5.1", protocol="openai-responses", backend="custom",
                       base_url="https://api.openai.com/v1")
        client = install_client(_server_call_response(
            {
                "kind": "search",
                "status": "completed",
                "action": {
                    "type": "search",
                    "queries": ["q"],
                    "sources": [
                        {"type": "url", "url": "https://a.example", "title": "A", "snippet": "sa"},
                    ],
                },
            },
            citations=[{"type": "url_citation", "url_citation": {
                "url": "https://b.example", "title": "B", "start_index": 0, "end_index": 3,
            }}],
            text="Answer summary",
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "https://a.example" in result.output
        assert "sa" in result.output
        assert "https://b.example" in result.output
        assert "Answer summary" in result.output
        call = client.calls[0]
        assert call["tools"] == [{"type": "web_search"}]
        assert call["include"] == ["web_search_call.action.sources"]

    def test_deepseek_responses_dialect(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai-responses",
                       backend="deepseek", base_url="https://api.deepseek.com")
        client = install_client(_server_call_response(
            {
                "kind": "deep_search",
                "status": "completed",
                "action": {
                    "type": "search",
                    "queries": ["q"],
                    "sources": [
                        {"type": "url", "url": "https://a.example", "title": "A",
                         "snippet": "deep snippet", "site_name": "Example"},
                    ],
                },
            },
            text="Deep summary",
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "deep snippet" in result.output
        call = client.calls[0]
        assert call["tools"] == [{"type": "deepseek_web_search"}]
        assert "include" not in call

    def test_deepseek_chat_dialect(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai", backend="deepseek",
                       base_url="https://api.deepseek.com")
        client = install_client(_server_call_response(
            {
                "kind": "search",
                "status": "completed",
                "action": {"type": "search", "queries": ["q"]},
                "sources": [
                    {"type": "url", "url": "https://c.example", "title": "C", "snippet": "chat snippet"},
                ],
            },
            citations=[{"type": "url_citation", "url_citation": {
                "url": "https://d.example", "title": "D",
            }}],
            text="Chat summary",
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "chat snippet" in result.output
        assert "https://d.example" in result.output
        assert "Chat summary" in result.output
        assert client.calls[0]["tools"] == [{"type": "deepseek_web_search"}]

    def test_deepseek_failed_call_returns_error(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai")
        install_client(_server_call_response(
            {
                "kind": "search",
                "status": "failed",
                "action": {"type": "search", "queries": ["q"]},
                "error": {"code": "unavailable"},
            },
            text="",
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert "unavailable" in result.output

    def test_dedupes_urls_and_caps_snippet(self, install_client):
        install_client(_search_response(
            {"type": "web_search_result", "title": "A", "url": "https://a.example", "snippet": "x" * 600},
            {"type": "web_search_result", "title": "A2", "url": "https://a.example", "snippet": "dup"},
        ))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.output.count("https://a.example") == 1
        assert "x" * 600 not in result.output
        assert "..." in result.output

    def test_max_total_chars_truncates_with_count(self, install_client):
        items = [
            {"type": "web_search_result", "title": f"T{i}", "url": f"https://x.example/{i}",
             "snippet": "s" * 400}
            for i in range(60)
        ]
        install_client(_search_response(*items, text=""))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert not result.error
        assert "more results omitted: output length limit" in result.output
        assert result.meta["num_results"] == 60
        assert len(result.output) < tool.max_total_chars + 2000

    def test_text_only_response_is_error(self, install_client):
        install_client(LLMResponse(content=[TextBlock(text="I have no search tool here")]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "did not invoke the server-side search" in result.output

    def test_invoked_without_result_is_error(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "server_tool_use", "id": "s1", "name": "web_search"}),
            TextBlock(text="searching..."),
        ]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "started the search but no structured result" in result.output

    def test_zero_hits_summary_labeled_as_answer(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "web_search_tool_result", "tool_use_id": "s1", "content": []}),
            TextBlock(text="no results found"),
        ]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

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
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert "[summary truncated by server-side output limit]" in result.output

    def test_truncated_summary_marked_for_length_stop_reason(self, install_client):
        """OpenAI 系适配器用 stop_reason=length 表示截断，也要标摘要截断。"""
        install_client(LLMResponse(
            content=[
                ServerBlock(raw={
                    "type": "server_tool_call",
                    "kind": "search",
                    "status": "completed",
                    "action": {"type": "search", "sources": [{"url": "https://a.example", "title": "A"}]},
                }),
                TextBlock(text="cut in the middle of a sente"),
            ],
            stop_reason="length",
        ))
        model = _model(name="gpt-5.1", protocol="openai-responses", backend="custom",
                       base_url="https://api.openai.com/v1")
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "[summary truncated by server-side output limit]" in result.output

    def test_responses_action_sources_used_when_call_sources_empty(self, install_client):
        """call 顶层 sources 为空列表时回退到 action.sources。"""
        model = _model(name="gpt-5.1", protocol="openai-responses", backend="custom",
                       base_url="https://api.openai.com/v1")
        install_client(_server_call_response({
            "kind": "search",
            "status": "completed",
            "sources": [],
            "action": {
                "type": "search",
                "queries": ["q"],
                "sources": [{"url": "https://a.example", "title": "A"}],
            },
        }, text="summary"))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "https://a.example" in result.output

    def test_overlong_summary_capped_before_returning(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_search_tool_result",
                "tool_use_id": "s1",
                "content": [{"type": "web_search_result", "title": "A", "url": "https://a.example"}],
            }),
            TextBlock(text="冗长摘要" * 2000),
        ]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        summary = result.output.split("Summary (server-side; may cite pages not listed above):\n", 1)[1]
        assert "冗长摘要" * 2000 not in result.output
        assert "[summary truncated]" in summary
        assert len(summary) < tool.max_summary_chars + 200

    def test_empty_response_is_error(self, install_client):
        install_client(LLMResponse(content=[]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error

    def test_error_object_in_content(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_search_tool_result",
                "content": {"type": "web_search_tool_result_error", "error_code": "unavailable"},
            }),
        ]))
        tool = ServerWebSearchTool(model_provider=lambda: _model())

        result = tool.execute(query="q")

        assert result.error
        assert "unavailable" in result.output

    def test_requires_query(self):
        tool = ServerWebSearchTool(model_provider=lambda: _model())
        assert tool.execute(query="  ").error

    def test_non_visible_model_rejected(self):
        tool = ServerWebSearchTool(
            model_provider=lambda: _model(name="gpt-4o", protocol="openai")
        )
        result = tool.execute(query="q")
        assert result.error
        assert "not available" in result.output

    def test_capability_missing_falls_back_to_next_dialect(self, install_client):
        handler_calls = []
        model = _deepseek_anthropic()  # 非官方 host：Anthropic 优先，DeepSeek 兜底
        client = install_client(responses=[
            _HTTPLikeError(
                '{"error":{"message":"The parameter tools[i].type ... unsupported server tool web_search_20250305"}}'
            ),
            _search_response(
                {"type": "web_search_result", "title": "A", "url": "https://a.example", "snippet": "sa"},
            ),
        ])
        tool = ServerWebSearchTool(
            model_provider=lambda: model,
            capability_missing_handler=lambda: handler_calls.append(1),
        )

        result = tool.execute(query="q")

        assert not result.error
        assert len(client.calls) == 2
        assert client.calls[0]["tools"] == [
            {"type": "web_search_20250305", "name": "web_search"}
        ]
        assert client.calls[1]["tools"] == [
            {"type": "deepseek_web_search", "name": "deepseek_web_search"}
        ]
        assert is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)
        assert not is_unsupported(model.name, DEEPSEEK_ANTHROPIC, TOOL_SEARCH)
        assert handler_calls == [1]

    def test_capability_missing_all_candidates_marks_and_errors(self, install_client):
        model = _model()
        install_client(exc=_HTTPLikeError(
            '{"error":{"message":"The parameter tools[i].type ... unsupported server tool web_search_20250305"}}'
        ))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert model.name in result.output
        assert is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)
        assert not tool_visible("web_search", model)
        assert tool_visible("web_fetch", model)

    def test_invalid_tool_type_marks_capability_missing(self, install_client):
        model = _model(name="gpt-5.1", protocol="openai-responses")
        install_client(exc=_HTTPLikeError('{"error":{"message":"Invalid tool type: web_search"}}'))
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert is_unsupported(model.name, RESPONSES_WEB_SEARCH, TOOL_SEARCH)

    def test_responses_fallback_from_deepseek_to_hosted_search(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai-responses",
                       backend="deepseek", base_url="https://api.deepseek.com")
        client = install_client(responses=[
            _HTTPLikeError('{"error":{"message":"Invalid tool type: deepseek_web_search"}}'),
            _server_call_response(
                {
                    "status": "completed",
                    "action": {
                        "type": "search",
                        "queries": ["q"],
                        "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                    },
                },
                text="hosted fallback",
            ),
        ])
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert not result.error
        assert "hosted fallback" in result.output
        assert client.calls[0]["tools"] == [{"type": "deepseek_web_search"}]
        assert client.calls[1]["tools"] == [{"type": "web_search"}]
        assert client.calls[1]["include"] == ["web_search_call.action.sources"]
        assert is_unsupported(model.name, DEEPSEEK_RESPONSES, TOOL_SEARCH)
        assert not is_unsupported(model.name, RESPONSES_WEB_SEARCH, TOOL_SEARCH)

    def test_access_denied_also_marks_capability_missing(self, install_client):
        install_client(exc=_HTTPLikeError("Access denied for web search. Please go to ..."))
        model = _model(name="va/deepseek-v4-flash")
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)

    def test_param_error_does_not_mark_capability(self, install_client):
        install_client(exc=_HTTPLikeError("HTTP 400 unsupported parameter reasoning_effort for tool"))
        model = _model()
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert available_search_dialects(model) == [ANTHROPIC_WEB_SEARCH]

    def test_generic_error_does_not_mark_capability(self, install_client):
        install_client(exc=_HTTPLikeError("network unreachable"))
        model = _model()
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert not is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)

    def test_gateway_no_fallback_is_translated_without_disabling(self, install_client):
        """网关侧 fallback 缺失：翻译成配置问题，不标记不支持。"""
        install_client(exc=_HTTPLikeError(
            "HTTP 400 No fallback model group found for lookup_groups=deepseek-v4.1"
        ))
        model = _model()
        tool = ServerWebSearchTool(model_provider=lambda: model)

        result = tool.execute(query="q")

        assert result.error
        assert "fallback" in result.output.lower()
        assert "gateway" in result.output.lower()
        assert not is_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)


# ========== 读网页工具 ==========

class TestWebFetchTool:
    def test_anthropic_dialect_returns_page_text(self, install_client):
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "srvtoolu_f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example Domain",
                        "source": {"type": "text", "media_type": "text/plain", "data": "Hello page body"},
                    },
                    "retrieved_at": "2026-01-01T00:00:00Z",
                },
            }),
            TextBlock(text="model summary"),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example Domain" in result.output
        assert "Content:\nHello page body" in result.output
        assert sw.UNTRUSTED_DATA_BEGIN in result.output and sw.UNTRUSTED_DATA_END in result.output
        call = client.calls[0]
        # 第三方网关：需同时声明 web_search 作为伴侣，并带 Claude Code 标记
        assert [t["type"] for t in call["tools"]] == [
            "web_search_20250305", "web_fetch_20250910",
        ]
        fetch_tool = call["tools"][1]
        assert fetch_tool["name"] == "web_fetch"
        assert fetch_tool["max_uses"] == 1
        assert "max_content_tokens" in fetch_tool
        assert call["system"] == [
            sw.CLAUDE_CODE_MARKER,
            tool._system_prompt(ANTHROPIC_WEB_FETCH),
        ]
        # 网关 web_extractor 关闭思考会 400，辅助请求沿用模型思考档位而非 off
        assert client.model_config is not None
        assert client.model_config.reasoning == "medium"

    def test_gateway_placeholders_are_normalized(self, install_client):
        """网关占位：url=about:blank、title=Fetched content、正文带 vanilla 前缀。"""
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "about:blank",
                    "content": {
                        "type": "document",
                        "title": "Fetched content",
                        "source": {
                            "type": "text",
                            "media_type": "text/plain",
                            "data": "This is the vanilla extracted tool response: Page body",
                        },
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "about:blank" not in result.output
        assert "Fetched content" not in result.output
        assert "Title:" not in result.output
        assert "Content:\nPage body" in result.output
        assert "vanilla extracted tool response" not in result.output

    def test_empty_page_url_falls_back_to_requested_url(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "",
                    "content": {
                        "type": "document",
                        "title": "Example Domain",
                        "source": {"type": "text", "media_type": "text/plain", "data": "Body"},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example Domain" in result.output

    def test_gateway_fetch_enables_thinking_when_model_off(self, install_client):
        model = _model(reasoning="off")
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example",
                        "source": {"type": "text", "media_type": "text/plain", "data": "Body"},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert client.model_config is not None and client.model_config.reasoning == "low"

    def test_gateway_fetch_uses_resolved_reasoning_level(self, install_client):
        """reasoning 缺省时用 resolve_level 结果（medium），而不是硬给 low。"""
        model = _model(reasoning=None)
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example",
                        "source": {"type": "text", "media_type": "text/plain", "data": "Body"},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert client.model_config is not None and client.model_config.reasoning == "medium"

    def test_official_anthropic_fetch_has_no_marker_or_companion(self, install_client):
        model = _model(base_url="https://api.anthropic.com")
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example Domain",
                        "source": {"type": "text", "media_type": "text/plain", "data": "Body"},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        call = client.calls[0]
        assert [t["type"] for t in call["tools"]] == ["web_fetch_20250910"]
        assert call["system"] == tool._system_prompt(ANTHROPIC_WEB_FETCH)
        # 官方端点不需要为网关开思考，辅助请求固定 off
        assert client.model_config is not None and client.model_config.reasoning == "off"

    def test_anthropic_pdf_not_parsed(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com/doc.pdf",
                    "content": {
                        "type": "document",
                        "title": "Doc",
                        "source": {"type": "base64", "media_type": "application/pdf", "data": "JVBERi0="},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com/doc.pdf")

        assert result.error
        assert "PDF" in result.output

    def test_anthropic_text_truncated_by_output_limit(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Long",
                        "source": {"type": "text", "media_type": "text/plain", "data": "x" * 20000},
                    },
                },
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "[page text truncated: output length limit]" in result.output
        assert len(result.output) < tool.max_total_chars + 500

    def test_anthropic_empty_text_falls_back_to_summary(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "f1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example",
                        "source": {"type": "text", "media_type": "text/plain", "data": ""},
                    },
                },
            }),
            TextBlock(text="Short summary."),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "Summary (server-side; page text was not returned):\nShort summary." in result.output

    def test_anthropic_error_code_gets_hint(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "s1",
                "content": {"type": "web_fetch_tool_result_error",
                            "error_code": "url_not_in_prior_context"},
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "url_not_in_prior_context" in result.output
        assert "prior conversation context" in result.output

    def test_deepseek_anthropic_dialect_summary_only(self, install_client):
        model = _deepseek_anthropic(
            backend="deepseek", base_url="https://api.deepseek.com/anthropic"
        )
        client = install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "s1",
                "content": {
                    "type": "web_fetch_result",
                    "url": "https://example.com",
                    "content": {
                        "type": "document",
                        "title": "Example Domain",
                        "source": {"data": ""},
                    },
                },
            }),
            TextBlock(text="This is an example page."),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example Domain" in result.output
        assert "This is an example page." in result.output
        assert "raw page text not returned" in result.output
        assert client.calls[0]["tools"] == [
            {"type": "deepseek_read_url", "name": "deepseek_read_url"}
        ]

    def test_deepseek_responses_action_nested_page(self, install_client):
        """Responses 的 open_page/read_link 把 page 放在 action 里。"""
        model = _model(name="deepseek-flash", protocol="openai-responses")
        install_client(_server_call_response(
            {
                "kind": "read_link",
                "status": "completed",
                "action": {
                    "type": "read_link",
                    "page": {"url": "https://example.com", "title": "Example"},
                    "signature": "sig",
                },
            },
            text="Page summary.",
        ))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example" in result.output
        assert "Page summary." in result.output

    def test_deepseek_responses_read_link(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai-responses")
        client = install_client(_server_call_response(
            {
                "kind": "read_link",
                "status": "completed",
                "action": {"type": "open_page", "url": "https://example.com"},
                "page": {"url": "https://example.com", "title": "Example", "published_at": None},
                "signature": "sig",
            },
            text="Page summary.",
        ))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "URL: https://example.com" in result.output
        assert "Title: Example" in result.output
        assert "Page summary." in result.output
        assert "raw page text not returned" in result.output
        assert client.calls[0]["tools"] == [{"type": "deepseek_read_url"}]

    def test_deepseek_chat_read_link(self, install_client):
        model = _model(name="deepseek-flash", protocol="openai")
        client = install_client(_server_call_response(
            {
                "kind": "read_link",
                "status": "completed",
                "action": {"type": "read_link", "url": "https://example.com"},
                "page": {"url": "https://example.com", "title": "Example"},
                "signature": "sig",
            },
            text="Chat page summary.",
        ))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert not result.error
        assert "Chat page summary." in result.output
        assert client.calls[0]["tools"] == [{"type": "deepseek_read_url"}]

    def test_deepseek_error_code_gets_hint(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={
                "type": "web_fetch_tool_result",
                "tool_use_id": "s1",
                "content": {"type": "web_fetch_tool_result_error",
                            "error_code": "url_not_accessible"},
            }),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "url_not_accessible" in result.output
        assert "unreachable from its network" in result.output

    def test_unknown_tool_tag_marks_capability_missing(self, install_client):
        model = _model()
        install_client(exc=_HTTPLikeError(
            '{"type":"error","error":{"type":"invalid_request_error","message":'
            '"tools.0.web_fetch_20250910: Input tag web_fetch_20250910 found using '
            'type does not match any of the expected tags"}}'
        ))
        tool = ServerWebFetchTool(model_provider=lambda: model)

        result = tool.execute(url="https://example.com")

        assert result.error
        assert is_unsupported(model.name, ANTHROPIC_WEB_FETCH, TOOL_FETCH)
        assert not tool_visible("web_fetch", model)
        assert tool_visible("web_search", model)

    def test_invalid_url_rejected(self):
        tool = ServerWebFetchTool(model_provider=lambda: _model())
        assert tool.execute(url="not-a-url").error
        assert tool.execute(url="ftp://example.com/x").error

    def test_no_content_is_error(self, install_client):
        install_client(LLMResponse(content=[]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error

    def test_text_only_response_is_error(self, install_client):
        install_client(LLMResponse(content=[
            TextBlock(text="I can't read that page for you here."),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "instead of starting the server-side fetch" in result.output
        assert "does not prove the page is unreachable" in result.output

    def test_invoked_without_fetch_result_is_error(self, install_client):
        install_client(LLMResponse(content=[
            ServerBlock(raw={"type": "server_tool_use", "id": "s1", "name": "web_fetch"}),
            TextBlock(text="reading..."),
        ]))
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert result.error
        assert "fetch was started but the endpoint returned no structured" in result.output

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
        tool = ServerWebFetchTool(model_provider=lambda: _model())

        result = tool.execute(url="https://example.com")

        assert "[summary truncated by server-side output limit]" in result.output

    def test_local_or_credential_url_rejected(self):
        tool = ServerWebFetchTool(model_provider=lambda: _model())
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

class TestAnthropicAdapterServerBlocks:
    @pytest.fixture
    def adapter(self):
        return AnthropicAdapter(_model())

    def test_parse_response_server_blocks(self, adapter):
        blocks, stop, _ = adapter.parse_response({
            "content": [
                {"type": "thinking", "thinking": "t", "signature": "s"},
                {"type": "server_tool_use", "id": "s1", "name": "web_search"},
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
        assert blocks[1].raw["name"] == "web_search"
        assert blocks[3].raw["signature"] == "sig"
        assert stop == "end_turn"

    def test_server_block_roundtrip(self):
        from core.llm.types import block_from_dict, block_to_dict

        raw = {"type": "web_fetch_tool_result", "tool_use_id": "x", "signature": "sig",
               "content": {"type": "web_fetch_result", "url": "https://e"}}
        assert block_to_dict(block_from_dict(raw)) == raw

    def test_server_tool_schema_not_cache_controlled(self, adapter):
        tools = [{"type": "web_search_20250305", "name": "web_search"}]
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=tools,
            model="claude-sonnet-5-5",
            max_tokens=100,
        )
        assert "cache_control" not in body["tools"][0]

    def test_normal_tool_still_cache_controlled_when_mixed(self, adapter):
        tools = [
            {"type": "deepseek_web_search", "name": "deepseek_web_search"},
            {"name": "read", "description": "Read", "input_schema": {"type": "object", "properties": {}}},
        ]
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=tools,
            model="claude-sonnet-5-5",
            max_tokens=100,
        )
        assert "cache_control" not in body["tools"][0]
        assert body["tools"][1]["cache_control"] == {"type": "ephemeral"}


class TestResponsesAdapterServerTools:
    def _adapter(self, **kwargs):
        return OpenAIResponsesAdapter(_model(
            name="gpt-5.1", protocol="openai-responses", backend="custom",
            base_url="https://api.openai.com/v1", **kwargs,
        ))

    def test_serialize_passthrough_server_tool(self):
        adapter = self._adapter(reasoning="off")
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[
                {"type": "web_search"},
                {"name": "read", "description": "Read", "input_schema": {"type": "object"}},
            ],
            model="gpt-5.1",
            max_tokens=4096,
        )
        assert body["tools"][0] == {"type": "web_search"}
        assert body["tools"][1]["type"] == "function"
        assert body["tools"][1]["name"] == "read"

    def test_serialize_include_with_reasoning_off(self):
        adapter = self._adapter(reasoning="off")
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[{"type": "web_search"}],
            model="gpt-5.1",
            max_tokens=4096,
            include=["web_search_call.action.sources"],
        )
        assert body["include"] == ["web_search_call.action.sources"]
        assert body["reasoning"] == {"effort": "none"}

    def test_serialize_include_merges_with_reasoning_encrypted(self):
        adapter = self._adapter(reasoning="medium")
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[{"type": "web_search"}],
            model="gpt-5.1",
            max_tokens=4096,
            include=["web_search_call.action.sources"],
        )
        assert "web_search_call.action.sources" in body["include"]
        assert "reasoning.encrypted_content" in body["include"]

    def test_parse_response_web_search_and_annotations(self):
        adapter = self._adapter()
        blocks, stop, _ = adapter.parse_response({
            "status": "completed",
            "output": [
                {
                    "type": "message",
                    "role": "assistant",
                    "content": [{
                        "type": "output_text",
                        "text": "Answer",
                        "annotations": [{
                            "type": "url_citation",
                            "url_citation": {"url": "https://a.example", "title": "A"},
                        }],
                    }],
                },
                {
                    "type": "web_search_call",
                    "id": "s1",
                    "status": "completed",
                    "kind": "search",
                    "action": {
                        "type": "search",
                        "queries": ["q"],
                        "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                    },
                },
            ],
            "usage": {"input_tokens": 1, "output_tokens": 2},
        })
        assert stop == "end_turn"
        assert isinstance(blocks[0], TextBlock)
        assert isinstance(blocks[1], ServerBlock) and blocks[1].raw["type"] == "url_citations"
        assert isinstance(blocks[2], ServerBlock)
        assert blocks[2].raw["type"] == "server_tool_call"
        assert blocks[2].raw["kind"] == "search"
        assert blocks[2].raw["action"]["sources"][0]["snippet"] == "sa"

    def _stream_now(self, events):
        from core.llm.assembler import BlockAssembler

        adapter = self._adapter()
        assembler = BlockAssembler()
        for chunk in adapter.translate_stream(events):
            assembler.push(chunk)
        return assembler.blocks

    def test_translate_stream_web_search_call_and_annotation(self):
        events = [
            {
                "type": "response.output_item.added",
                "output_index": 0,
                "item": {
                    "type": "web_search_call", "id": "s1", "status": "in_progress",
                    "kind": "search", "action": {"type": "search", "queries": ["q"]},
                },
            },
            {"type": "response.web_search_call.searching", "output_index": 0, "item_id": "s1"},
            {
                "type": "response.output_item.added",
                "output_index": 1,
                "item": {"type": "message", "id": "m1", "role": "assistant", "content": []},
            },
            {"type": "response.output_text.delta", "output_index": 1, "item_id": "m1", "delta": "Answer"},
            {
                "type": "response.output_text.annotation.added",
                "output_index": 1, "item_id": "m1",
                "annotation": {"type": "url_citation", "url_citation": {
                    "url": "https://a.example", "title": "A",
                }},
            },
            {
                "type": "response.output_item.done",
                "output_index": 0,
                "item": {
                    "type": "web_search_call", "id": "s1", "status": "completed", "kind": "search",
                    "action": {
                        "type": "search", "queries": ["q"],
                        "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                    },
                },
            },
            {
                "type": "response.output_item.done",
                "output_index": 1,
                "item": {
                    "type": "message", "id": "m1", "role": "assistant",
                    "content": [{"type": "output_text", "text": "Answer"}],
                },
            },
            {
                "type": "response.completed",
                "response": {
                    "status": "completed",
                    "output": [
                        {
                            "type": "web_search_call", "id": "s1", "status": "completed",
                            "kind": "search",
                            "action": {
                                "type": "search", "queries": ["q"],
                                "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                            },
                        },
                        {
                            "type": "message", "id": "m1", "role": "assistant",
                            "content": [{"type": "output_text", "text": "Answer"}],
                        },
                    ],
                    "usage": {"input_tokens": 1, "output_tokens": 2},
                },
            },
        ]
        blocks = self._stream_now(events)
        texts = [b.text for b in blocks if isinstance(b, TextBlock)]
        assert "".join(texts) == "Answer"
        server_types = [b.raw.get("type") for b in blocks if isinstance(b, ServerBlock)]
        assert "server_tool_call" in server_types
        assert "url_citations" in server_types
        calls = [b.raw for b in blocks if isinstance(b, ServerBlock) and b.raw.get("type") == "server_tool_call"]
        assert calls[-1]["action"]["sources"][0]["snippet"] == "sa"
        cites = [b.raw for b in blocks if isinstance(b, ServerBlock) and b.raw.get("type") == "url_citations"]
        assert len(cites) == 1
        assert cites[0]["citations"][0]["url_citation"]["url"] == "https://a.example"


class TestChatAdapterServerTools:
    def _adapter(self, **kwargs):
        return OpenAIAdapter(_model(
            name="deepseek-flash", protocol="openai", backend="deepseek",
            base_url="https://api.deepseek.com", **kwargs,
        ))

    def test_serialize_passthrough_server_tool(self):
        adapter = self._adapter()
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[
                {"type": "deepseek_web_search"},
                {"name": "read", "description": "Read", "input_schema": {"type": "object"}},
            ],
            model="deepseek-flash",
            max_tokens=4096,
        )
        assert body["tools"][0] == {"type": "deepseek_web_search"}
        assert body["tools"][1]["type"] == "function"
        assert body["tools"][1]["function"]["name"] == "read"

    def test_prompt_cache_skips_server_tool(self):
        adapter = self._adapter(cache_control="true")
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[{"type": "deepseek_web_search"}],
            model="deepseek-flash",
            max_tokens=4096,
        )
        assert "cache_control" not in body["tools"][0]

    def test_prompt_cache_applies_to_normal_tool_when_mixed(self):
        adapter = self._adapter(cache_control="true")
        body = adapter.serialize(
            messages=[Message(role="user", content="q")],
            system="",
            tools=[
                {"name": "read", "description": "Read", "input_schema": {"type": "object"}},
                {"type": "deepseek_web_search"},
            ],
            model="deepseek-flash",
            max_tokens=4096,
        )
        assert body["tools"][0]["cache_control"] == {"type": "ephemeral"}
        assert "cache_control" not in body["tools"][1]

    def test_parse_response_server_tool_calls_and_annotations(self):
        adapter = self._adapter()
        blocks, stop, _ = adapter.parse_response({
            "choices": [{
                "message": {
                    "role": "assistant",
                    "content": "Answer",
                    "server_tool_calls": [{
                        "index": 0,
                        "reasoning_content": "think",
                        "calls": [
                            {
                                "index": 0, "id": "c1", "type": "deepseek_web_search",
                                "kind": "search", "action": {"type": "search", "queries": ["q"]},
                                "status": "completed",
                                "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                            },
                            {
                                "index": 1, "id": "c2", "type": "deepseek_read_url",
                                "kind": "read_link",
                                "action": {"type": "read_link", "url": "https://b.example"},
                                "status": "completed",
                                "page": {"url": "https://b.example", "title": "B"},
                                "signature": "sig",
                            },
                        ],
                    }],
                    "annotations": [{
                        "type": "url_citation",
                        "url_citation": {"url": "https://a.example", "title": "A",
                                         "start_index": 0, "end_index": 5},
                    }],
                },
                "finish_reason": "stop",
            }],
            "usage": {"prompt_tokens": 1, "completion_tokens": 2},
        })
        assert stop == "end_turn"
        assert isinstance(blocks[0], TextBlock)
        server_raws = [b.raw for b in blocks[1:] if isinstance(b, ServerBlock)]
        call_blocks = [r for r in server_raws if r["type"] == "server_tool_call"]
        assert len(call_blocks) == 2
        assert call_blocks[0]["kind"] == "search"
        assert call_blocks[0]["wire_type"] == "deepseek_web_search"
        assert call_blocks[0]["reasoning_content"] == "think"
        assert call_blocks[0]["sources"][0]["snippet"] == "sa"
        assert call_blocks[1]["kind"] == "read_link"
        assert call_blocks[1]["signature"] == "sig"
        citation_blocks = [r for r in server_raws if r["type"] == "url_citations"]
        assert len(citation_blocks) == 1
        assert citation_blocks[0]["citations"][0]["url_citation"]["url"] == "https://a.example"

    def test_translate_stream_final_chunk_server_data(self):
        from core.llm.assembler import BlockAssembler

        adapter = self._adapter()
        events = [
            {"choices": [{"delta": {"content": "Hello"}, "finish_reason": None}]},
            {
                "choices": [{
                    "delta": {
                        "server_tool_calls": [{
                            "index": 0,
                            "reasoning_content": "",
                            "calls": [{
                                "index": 0, "id": "c1", "type": "deepseek_web_search",
                                "kind": "search", "action": {"type": "search", "queries": ["q"]},
                                "status": "completed",
                                "sources": [{"url": "https://a.example", "title": "A", "snippet": "sa"}],
                            }],
                        }],
                        "annotations": [{
                            "type": "url_citation",
                            "url_citation": {"url": "https://a.example", "title": "A"},
                        }],
                    },
                    "finish_reason": "stop",
                }],
            },
        ]
        assembler = BlockAssembler()
        for chunk in adapter.translate_stream(events):
            assembler.push(chunk)
        blocks = assembler.blocks
        assert "".join(b.text for b in blocks if isinstance(b, TextBlock)) == "Hello"
        server_types = [b.raw.get("type") for b in blocks if isinstance(b, ServerBlock)]
        assert "server_tool_call" in server_types
        assert "url_citations" in server_types
        assert assembler.stop_reason == "end_turn"
        # server_tool_event 事件不应导致异常
        chunks = list(adapter.translate_stream([
            {"choices": [{"delta": {}, "server_tool_event": {"type": "call_started"}}]},
        ]))
        assert isinstance(chunks, list)


# ========== include 全链路 ==========

class TestIncludeThreading:
    def test_chat_forwards_include_to_chat_stream_when_requires_streaming(self):
        from core.llm.client import LLMClient

        sentinel = LLMResponse(content=[TextBlock(text="ok")])
        called: dict = {}

        def fake_chat_stream(**kwargs):
            called.update(kwargs)
            return sentinel

        client = object.__new__(LLMClient)
        client.adapter = types.SimpleNamespace(requires_streaming=True)
        client.chat_stream = fake_chat_stream

        out = client.chat(
            messages=[Message(role="user", content="q")],
            include=["web_search_call.action.sources"],
        )

        assert out is sentinel
        assert called["include"] == ["web_search_call.action.sources"]

    def test_chat_stream_passes_include_to_serialize(self):
        from core.llm.client import LLMClient

        class _FakeAdapter:
            api_url = "http://x"

            def __init__(self):
                self.kwargs: dict = {}

            def serialize(self, **kwargs):
                self.kwargs = kwargs
                return {}

            def build_request_headers(self, session_id=""):
                return {}

            def translate_stream(self, events):
                yield StreamChunk.finish_chunk("end_turn")

        class _FakeTransport:
            def stream(self, *args, **kwargs):
                return []

            def with_retry(self, fn, **kwargs):
                return fn()

            def close(self):
                pass

        adapter = _FakeAdapter()
        client = object.__new__(LLMClient)
        client.adapter = adapter
        client.transport = _FakeTransport()
        client.config = _model(name="gpt-5.1", protocol="openai-responses")
        client.model_name = "gpt-5.1"
        client.max_tokens = 100
        client.sensitive_dir = None

        client.chat_stream(
            messages=[Message(role="user", content="q")],
            include=["web_search_call.action.sources"],
        )

        assert adapter.kwargs.get("include") == ["web_search_call.action.sources"]


# ========== Runner 可见性 ==========

class TestRunnerVisibility:
    def _runner(self, model):
        from core.session.session_runner import SessionRunner

        runner = object.__new__(SessionRunner)
        runner.role = "master"
        runner.tools = [
            ServerWebSearchTool(),
            ServerWebFetchTool(),
            types.SimpleNamespace(name="browser_web_search"),
            types.SimpleNamespace(name="read"),
        ]
        runner.model = model
        runner._turn_interface = "web"
        return runner

    def test_anthropic_model_exposes_both(self):
        runner = self._runner(_model())
        names = [t.name for t in runner._eligible_tools()]
        assert "web_search" in names and "web_fetch" in names
        assert "browser_web_search" in names

    def test_responses_non_deepseek_only_search(self):
        runner = self._runner(_model(name="gpt-5.1", protocol="openai-responses"))
        names = [t.name for t in runner._eligible_tools()]
        assert "web_search" in names
        assert "web_fetch" not in names

    def test_chat_non_deepseek_hides_both(self):
        runner = self._runner(_model(name="gpt-4o", protocol="openai"))
        names = [t.name for t in runner._eligible_tools()]
        assert "web_search" not in names
        assert "web_fetch" not in names
        assert "browser_web_search" in names

    def test_chat_deepseek_exposes_both(self):
        runner = self._runner(_model(name="deepseek-flash", protocol="openai"))
        names = [t.name for t in runner._eligible_tools()]
        assert "web_search" in names and "web_fetch" in names

    def test_unsupported_hides_only_that_tool(self):
        model = _deepseek_anthropic()
        # 非官方 host：禁用两个搜索候选 → web_search 隐藏，web_fetch 仍可见
        mark_unsupported(model.name, ANTHROPIC_WEB_SEARCH, TOOL_SEARCH)
        mark_unsupported(model.name, DEEPSEEK_ANTHROPIC, TOOL_SEARCH)
        runner = self._runner(model)
        names = [t.name for t in runner._eligible_tools()]
        assert "web_search" not in names
        assert "web_fetch" in names

    def test_execute_tool_rejects_hidden_server_tool(self):
        runner = self._runner(_model(name="gpt-4o", protocol="openai"))
        out = runner._execute_tool("web_fetch", {}, "t1")
        assert out["is_error"] is True
        assert out["tool_use_id"] == "t1"
        assert "not available" in out["content"]

# ========== 主请求 400 兜底（网关误改写成 web_search_preview） ==========

_LITELLM_RESPONSES_400 = (
    '{"type":"error","error":{"type":"invalid_request_error","message":'
    '"litellm.BadRequestError: OpenAIException - {\\"error\\":{\\"message\\":'
    '\\"Failed to deserialize the JSON body into the target type: tools[1].type: '
    'unknown variant `web_search_preview`, expected `function` or `namespace` '
    'at line 1 column 594385\\",\\"type\\":\\"Bad Request\\",'
    '\\"param\\":\\"body.tools.1.type\\",\\"code\\":400}}}}'
)


def _http_400(body: str):
    import httpx

    req = httpx.Request("POST", "http://gateway/v1/messages")
    resp = httpx.Response(status_code=400, request=req, content=body.encode("utf-8"))
    return httpx.HTTPStatusError(f"HTTP 400: {body[:80]}", request=req, response=resp)


def _schemas():
    return [
        {"name": "bash", "description": "run", "input_schema": {"type": "object"}},
        {"name": "web_search", "description": "search", "input_schema": {"type": "object"}},
        {"name": "read", "description": "read", "input_schema": {"type": "object"}},
    ]


class TestClassifyRejectedServerTool:
    def test_index_points_at_web_search(self):
        exc = _http_400(_LITELLM_RESPONSES_400)
        assert sw.classify_rejected_server_tool(exc, _schemas()) == "web_search"

    def test_index_points_at_other_tool_returns_none(self):
        body = _LITELLM_RESPONSES_400.replace("tools[1]", "tools[0]")
        exc = _http_400(body)
        assert sw.classify_rejected_server_tool(exc, _schemas()) is None

    def test_no_index_falls_back_to_capability_text(self):
        exc = _http_400('{"error":{"message":"Invalid tool type: web_search"}}')
        assert sw.classify_rejected_server_tool(exc, _schemas()) == "web_search"

    def test_non_400_is_ignored(self):
        exc = _http_400(_LITELLM_RESPONSES_400)
        exc.response.status_code = 500
        assert sw.classify_rejected_server_tool(exc, _schemas()) is None

    def test_unrelated_400_is_none(self):
        exc = _http_400('{"error":{"message":"max_tokens too large"}}')
        assert sw.classify_rejected_server_tool(exc, _schemas()) is None


class TestMainRequestFallback:
    """主请求被网关点名服务端联网工具时：标不支持、摘除工具并重试一次。"""

    @staticmethod
    def _runner(monkeypatch, chat_impl, model=None):
        from unittest.mock import MagicMock

        from core.output_sink import OutputSink
        from core.session_runner_runtime.executor import TurnExecutor

        model = model or _model(name="dgx", protocol="anthropic",
                                base_url="http://ai.bg114.com.cn/llm")
        agent = MagicMock()
        agent.model = model
        agent.client = MagicMock()
        agent.client.base_url = model.base_url
        agent.sink = OutputSink()
        agent._stopped = False
        agent._session_id = "sess"
        agent.chat_calls = []
        agent.chat_stream_calls = []

        def _chat(**kw):
            agent.chat_calls.append(kw)
            return chat_impl(kw)

        def _stream(**kw):
            agent.chat_stream_calls.append(kw)
            return chat_impl(kw)

        agent.client.chat.side_effect = _chat
        agent.client.chat_stream.side_effect = _stream
        executor = TurnExecutor(agent)
        executor._prepare_messages_for_llm = MagicMock(return_value=[])
        monkeypatch.setattr(
            "core.session_runner_runtime.executor.time.sleep", lambda *a, **k: None
        )
        return executor, agent

    @staticmethod
    def _ok():
        return LLMResponse(content=[TextBlock(text="ok")], stop_reason="end_turn")

    def test_streaming_drops_web_search_and_retries(self, monkeypatch):
        calls = {"n": 0}

        def impl(kw):
            calls["n"] += 1
            if calls["n"] == 1:
                assert [s["name"] for s in kw["tools"]] == ["bash", "web_search", "read"]
                raise _http_400(_LITELLM_RESPONSES_400)
            assert [s["name"] for s in kw["tools"]] == ["bash", "read"]
            return self._ok()

        executor, agent = self._runner(monkeypatch, impl)
        resp = executor._call_llm_streaming("sys", tools=_schemas())

        assert resp.get_text() == "ok"
        assert len(agent.chat_stream_calls) == 2
        model = agent.model
        assert not tool_visible("web_search", model)
        assert tool_visible("web_fetch", model)

    def test_non_streaming_drops_web_search_and_retries(self, monkeypatch):
        calls = {"n": 0}

        def impl(kw):
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_400(_LITELLM_RESPONSES_400)
            assert [s["name"] for s in kw["tools"]] == ["bash", "read"]
            return self._ok()

        executor, agent = self._runner(monkeypatch, impl)
        resp = executor._call_llm_non_streaming("sys", tools=_schemas())

        assert resp.get_text() == "ok"
        assert len(agent.chat_calls) == 2
        assert not tool_visible("web_search", agent.model)

    def test_other_tool_400_not_dropped(self, monkeypatch):
        body = _LITELLM_RESPONSES_400.replace("tools[1]", "tools[0]")

        def impl(kw):
            raise _http_400(body)

        executor, agent = self._runner(monkeypatch, impl)
        with pytest.raises(RuntimeError):
            executor._call_llm_streaming("sys", tools=_schemas())
        assert len(agent.chat_stream_calls) == 1
        assert tool_visible("web_search", agent.model)


class TestMarkToolUnsupported:
    def test_disables_all_candidate_dialects(self):
        model = _deepseek_anthropic()
        assert caps.mark_tool_unsupported(model, "web_search") is True
        assert not tool_visible("web_search", model)
        assert tool_visible("web_fetch", model)

    def test_unknown_tool_returns_false(self):
        assert caps.mark_tool_unsupported(_model(), "bash") is False

    def test_mark_tool_unsupported_scoped_to_endpoint(self):
        """同名模型的不同端点互不牵连：网关 A 不支持不影响端点 B。"""
        a = _model(name="dgx", base_url="http://a.example/llm")
        b = _model(name="dgx", base_url="http://b.example/llm")
        assert caps.mark_tool_unsupported(a, "web_search") is True
        assert not tool_visible("web_search", a)
        assert tool_visible("web_search", b)
        assert is_unsupported("dgx", ANTHROPIC_WEB_SEARCH, TOOL_SEARCH, base_url=a.base_url)
        assert not is_unsupported("dgx", ANTHROPIC_WEB_SEARCH, TOOL_SEARCH, base_url=b.base_url)
