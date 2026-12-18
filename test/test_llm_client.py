"""LLMClient 测试：工厂、结构化输出修复与协议往返（剧本化假传输层）。"""


import json

import pytest

from core.config import ResolvedModel
from core.llm import (
    AnthropicAdapter,
    LLMClient,
    Message,
    OpenAIAdapter,
    create_llm_client,
)
from test.support import ScriptedTransport, make_dgx_config, patch_llm_transport


class TestFactory:
    def test_create_anthropic_client(self):
        config = ResolvedModel(name="test", api_key="key", protocol="anthropic")
        client = create_llm_client(config)
        assert isinstance(client.adapter, AnthropicAdapter)
        client.close()

    def test_create_openai_client(self):
        config = ResolvedModel(name="gpt-4o", api_key="key", protocol="openai")
        client = create_llm_client(config)
        assert isinstance(client.adapter, OpenAIAdapter)
        client.close()

    def test_unknown_type_raises_error(self):
        config = ResolvedModel(name="test", api_key="key", protocol="unknown")
        with pytest.raises(ValueError, match="Unsupported protocol"):
            create_llm_client(config)


# ========== AnthropicAdapter ==========


class TestChatStructuredRetry:
    """chat_structured 解析失败时单次重试：坏 JSON 是 LLM 偶发失败，重试通常恢复。"""

    @staticmethod
    def _client(calls, arguments_first, arguments_second):
        config = ResolvedModel(
            name="gpt-4o", api_key="key", protocol="openai",
            base_url="https://api.openai.com",
        )
        adapter = OpenAIAdapter(config)

        def _resp(arguments):
            return 200, {}, {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1", "type": "function",
                            "function": {"name": "output", "arguments": arguments},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            }

        class FakeTransport:
            def with_retry(self, op, **k):
                return op()

            def post(self, url, headers, body, timeout=None):
                calls.append(body)
                return (*_resp(arguments_first if len(calls) == 1 else arguments_second), b"{}")

        return LLMClient(adapter=adapter, transport=FakeTransport(), config=config)

    def test_retries_once_on_bad_json(self):
        calls = []
        client = self._client(
            calls,
            '{"memories": [broken',  # 第一次：无法修复的坏 JSON（无完整元素边界）
            '{"memories": [{"type": "fact", "title": "ok"}]}',  # 第二次：合法
        )
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out == {"memories": [{"type": "fact", "title": "ok"}]}
        assert len(calls) == 2  # 只重试一次

    def test_gives_up_after_second_failure(self):
        calls = []
        client = self._client(calls, "{bad", "{bad}")  # 两次都坏 → 抛出
        with pytest.raises(ValueError, match="Failed to parse structured output"):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
            )
        assert len(calls) == 2  # 重试后仍失败才抛出


class TestChatStructuredTruncationRepair:
    """工具参数 JSON 被 max_tokens 截断时，_repair_truncated_json 抢救完整前缀。

    回归：整合/提取输出常在字符串中间、元素中间或元素结束后被截断，旧实现直接
    抛错导致整批失败；修复后保留已完成元素，仅丢弃末尾不完整元素。
    """

    @staticmethod
    def _client(calls, arguments):
        config = ResolvedModel(
            name="gpt-4o", api_key="key", protocol="openai",
            base_url="https://api.openai.com",
        )
        adapter = OpenAIAdapter(config)

        def _resp():
            return 200, {}, {
                "choices": [{
                    "message": {
                        "content": "",
                        "tool_calls": [{
                            "id": "call_1", "type": "function",
                            "function": {"name": "output", "arguments": arguments},
                        }],
                    },
                    "finish_reason": "tool_calls",
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            }

        class FakeTransport:
            def with_retry(self, op, **k):
                return op()

            def post(self, url, headers, body, timeout=None):
                calls.append(body)
                return (*_resp(), b"{}")

        return LLMClient(adapter=adapter, transport=FakeTransport(), config=config)

    def test_missing_closing_brace_repaired(self):
        """截断在最后一个元素之后（缺 ]}）→ 补齐闭合括号后解析，无需重试。"""
        calls = []
        args = ('{"ops": [{"op": "store", "type": "fact", "title": "A", "content": "a"},'
                ' {"op": "update", "name": "b", "content": "b2"}')  # 缺末尾 ]}
        client = self._client(calls, args)
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out["ops"][1] == {"op": "update", "name": "b", "content": "b2"}
        assert len(calls) == 1  # 修复成功，不触发重试

    def test_truncated_mid_element_drops_tail(self):
        """截断在最后一个元素中间（未闭合字符串）→ 丢弃不完整尾部，保留完整元素。"""
        calls = []
        args = ('{"ops": [{"op": "store", "title": "ok", "content": "c"},'
                ' {"op": "update", "name": "x", "content": "partial')
        client = self._client(calls, args)
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out == {"ops": [{"op": "store", "title": "ok", "content": "c"}]}
        assert len(calls) == 1

    def test_unrepairable_truncation_still_raises(self):
        """无任何完整元素边界 → 无法修复，走单次重试后抛出。"""
        calls = []
        client = self._client(calls, '{"ops": [{"op": "store", "content": "ab')
        with pytest.raises(ValueError, match="Failed to parse structured output"):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
            )
        assert len(calls) == 2


class TestChatStructuredTextFallback:
    """end_turn（模型未调用工具但正文含 JSON）时从正文解析的兜底。

    回归：小模型/工具调用异常时常直接输出 '{"ops": [...]}' 而非调用工具，
    旧实现直接抛错导致提取/整合退化。
    """

    @staticmethod
    def _client(calls, *responses):
        config = ResolvedModel(
            name="gpt-4o", api_key="key", protocol="openai",
            base_url="https://api.openai.com",
        )
        adapter = OpenAIAdapter(config)

        def _resp(content):
            return 200, {}, {
                "choices": [{
                    "message": {"content": content},  # 无 tool_calls → end_turn
                    "finish_reason": "stop",
                }],
                "usage": {"prompt_tokens": 5, "completion_tokens": 5},
            }

        class FakeTransport:
            def with_retry(self, op, **k):
                return op()

            def post(self, url, headers, body, timeout=None):
                calls.append(body)
                return (*_resp(responses[len(calls) - 1]), b"{}")

        return LLMClient(adapter=adapter, transport=FakeTransport(), config=config)

    def test_end_turn_text_json_parsed(self):
        calls = []
        client = self._client(
            calls,
            '{"memories": [{"type": "fact", "title": "t", "content": "c"}]}',
        )
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out == {"memories": [{"type": "fact", "title": "t", "content": "c"}]}
        assert len(calls) == 1  # 正文解析成功，无需重试

    def test_end_turn_fenced_json_parsed(self):
        """markdown 围栏包裹的 JSON 也能解析。"""
        calls = []
        client = self._client(calls, '```json\n{"ops": []}\n```')
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out == {"ops": []}
        assert len(calls) == 1

    def test_end_turn_prose_wrapping_json_parsed(self):
        """散文包裹的 JSON（'Here you go: {json}'）也能解析。"""
        calls = []
        client = self._client(calls, 'Here you go:\n{"ops": []}\nDone.')
        out = client.chat_structured(
            messages=[Message(role="user", content="hi")],
            output_schema={"type": "object", "properties": {}},
        )
        assert out == {"ops": []}
        assert len(calls) == 1

    def test_end_turn_prose_raises(self):
        """纯散文（无 JSON）仍失败并重试一次。"""
        calls = []
        client = self._client(calls, "No memories found.", "Still nothing.")
        with pytest.raises(ValueError, match="Expected tool call"):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
            )
        assert len(calls) == 2  # 重试后仍失败才抛出


# ========== 连接探测 ==========


class TestConnectionProbe:
    """test_connection 用极小的 max_tokens：不发网络，只断言请求参数。"""

    def test_probe_uses_tiny_output_budget(self, monkeypatch):
        config = ResolvedModel(name="m", api_key="key", protocol="anthropic",
                               base_url="https://example.invalid", max_output_tokens=32768)
        client = create_llm_client(config)
        calls: list[dict] = []

        def _fake_chat(messages, **kwargs):
            calls.append(kwargs)
            from core.llm.types import LLMResponse, TextBlock
            return LLMResponse(content=[TextBlock(text="ok")], stop_reason="end_turn")

        monkeypatch.setattr(client, "chat", _fake_chat)
        success, _ = client.test_connection()
        client.close()

        assert success is True
        assert calls and calls[0]["max_tokens"] == 10


# ========== DGX 集成测试（真实 LLM 调用） ==========



class TestLLMClientProtocols:
    """LLMClient 的协议往返：请求序列化 + 响应解析，覆盖 Anthropic / OpenAI。

    用剧本化假传输层，断言 cili 自己的代码路径，不依赖网络与模型随机性。
    """

    @pytest.fixture(params=["anthropic", "openai"], ids=["anthropic", "openai"])
    def client(self, request, monkeypatch):
        """按协议创建 LLMClient，传输层替换为 ScriptedTransport。"""
        transport = patch_llm_transport(
            monkeypatch, [ScriptedTransport.text("hello")])
        config = make_dgx_config(request.param)
        client = create_llm_client(config.model_for_role("master"))
        yield client, request.param, transport
        client.close()

    def test_connection(self, client):
        """test_connection() 走通最小请求，返回成功。"""
        c, protocol, transport = client
        success, message = c.test_connection()
        assert success is True, f"[{protocol}] test_connection() failed: {message}"
        assert len(transport.requests) == 1

    def test_chat_basic(self, client):
        """chat() 返回文本与标准 stop_reason。"""
        c, protocol, _ = client
        response = c.chat(
            messages=[Message(role="user", content="Say 'hello' in one word.")],
            max_tokens=500,
        )
        assert response.get_text() == "hello"
        assert response.stop_reason in ("end_turn", "stop")

    def test_request_is_serialized(self, client):
        """请求体包含系统提示与用户消息（协议各自格式）。"""
        c, protocol, transport = client
        c.chat(
            messages=[Message(role="user", content="用一句话介绍北京")],
            system="你是助手",
            max_tokens=1000,
        )
        body = transport.requests[0]
        serialized = json.dumps(body, ensure_ascii=False)
        assert "用一句话介绍北京" in serialized
        assert "你是助手" in serialized

    def test_chat_stream(self, client):
        """chat_stream() 通过 on_text 回调收集文本并返回累积响应。"""
        c, protocol, transport = client
        text_parts = []
        response = c.chat_stream(
            messages=[Message(role="user", content="Count from 1 to 5.")],
            max_tokens=500,
            on_text=text_parts.append,
        )
        assert response.get_text() == "hello"
        assert "".join(text_parts) == "hello"
        assert response.stop_reason in ("end_turn", "stop")

    def test_usage_returned(self, client):
        """chat() 返回 usage 信息。"""
        c, protocol, _ = client
        response = c.chat(
            messages=[Message(role="user", content="1+1=?")],
            max_tokens=500,
        )
        assert response.usage is not None
        assert response.usage.input_tokens > 0
        assert response.usage.output_tokens > 0

    def test_tool_call_parsed(self, client, monkeypatch):
        """工具调用块被正确解析（两条协议各自的字段形态）。"""
        c, protocol, transport = client
        transport._steps = [ScriptedTransport.tool_call("bash", {"command": "echo hi"})]
        response = c.chat(
            messages=[Message(role="user", content="run it")],
            tools=[{"name": "bash", "description": "run",
                    "input_schema": {"type": "object"}}],
            max_tokens=100,
        )
        calls = response.get_tool_calls()
        assert calls and calls[0].name == "bash"
        assert "echo hi" in calls[0].arguments


class TestChatStructuredTruncationRetry:
    """截断是确定性失败：只在能抬预算时重试一次，否则立即抛出。"""

    @staticmethod
    def _client(calls, finish_reasons, arguments="{"):
        config = ResolvedModel(
            name="gpt-4o", api_key="key", protocol="openai",
            base_url="https://api.openai.com",
        )
        adapter = OpenAIAdapter(config)

        class FakeTransport:
            def with_retry(self, op, **k):
                return op()

            def post(self, url, headers, body, timeout=None):
                calls.append(body)
                finish = finish_reasons[min(len(calls) - 1, len(finish_reasons) - 1)]
                data = {
                    "choices": [{
                        "message": {"content": ""},
                        "finish_reason": finish,
                    }],
                    "usage": {"prompt_tokens": 5,
                              "completion_tokens": body["max_tokens"]
                              if finish == "length" else 5},
                }
                return 200, {}, data, b"{}"

        return LLMClient(adapter=adapter, transport=FakeTransport(), config=config)

    def test_truncated_with_room_retries_with_doubled_budget(self):
        calls = []
        client = self._client(calls, ["length", "stop"])
        client.max_tokens = 8000
        with pytest.raises(ValueError):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
                max_tokens=2000,
            )
        assert [c["max_tokens"] for c in calls] == [2000, 4000]

    def test_truncated_at_model_cap_does_not_retry(self):
        calls = []
        client = self._client(calls, ["length"])
        client.max_tokens = 2000
        with pytest.raises(ValueError):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
                max_tokens=2000,
            )
        assert len(calls) == 1  # 无空间可抬，不做无意义重试

    def test_bad_json_still_retries_with_same_budget(self):
        calls = []
        client = self._client(calls, ["stop"], arguments="{bad")
        client.max_tokens = 8000
        with pytest.raises(ValueError):
            client.chat_structured(
                messages=[Message(role="user", content="hi")],
                output_schema={"type": "object", "properties": {}},
                max_tokens=2000,
            )
        assert [c["max_tokens"] for c in calls] == [2000, 2000]


class _RawStreamTransport:
    """直接按事件列表吐 SSE 事件的假传输层（构造截断流用）。"""

    def __init__(self, events):
        self.events = events
        self.requests = []

    def stream(self, url, headers, body, stop_check=None, timeout=None):
        yield from self.events

    def with_retry(self, operation, total_timeout=None, stop_check=None,
                   max_retries=None):
        return operation()

    def close(self):
        pass


class TestChatStreamTruncation:
    """流截断判定：未收到 finish chunk 时按 usage / 内容形态区分截断与兼容。"""

    @staticmethod
    def _client(events):
        config = ResolvedModel(
            name="m", api_key="key", protocol="anthropic",
            base_url="https://example.invalid",
        )
        c = create_llm_client(config)
        c.transport = _RawStreamTransport(events)
        return c

    @staticmethod
    def _reasoning_events(*, with_usage: bool, thinking: str = "mom+"):
        events = []
        if with_usage:
            events.append({
                "type": "message_start",
                "message": {"model": "m", "usage": {"input_tokens": 12, "output_tokens": 0}},
            })
        events += [
            {"type": "content_block_start", "index": 0,
             "content_block": {"type": "thinking"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "thinking_delta", "thinking": thinking}},
        ]
        return events

    def test_reasoning_only_with_zero_usage_raises(self):
        from core.llm.errors import StreamErrorEvent

        c = self._client(self._reasoning_events(with_usage=False))
        with pytest.raises(StreamErrorEvent, match="截断"):
            c.chat_stream(messages=[Message(role="user", content="hi")], max_tokens=100)

    def test_reasoning_only_with_usage_raises(self):
        from core.llm.errors import StreamErrorEvent

        c = self._client(self._reasoning_events(with_usage=True))
        with pytest.raises(StreamErrorEvent, match="截断"):
            c.chat_stream(messages=[Message(role="user", content="hi")], max_tokens=100)

    def test_text_with_zero_usage_raises(self):
        from core.llm.errors import StreamErrorEvent

        c = self._client([
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hello"}},
        ])
        with pytest.raises(StreamErrorEvent, match="截断"):
            c.chat_stream(messages=[Message(role="user", content="hi")], max_tokens=100)

    def test_compatible_server_text_with_usage_no_finish_allowed(self):
        """有正文且带 usage、只缺 finish chunk 的兼容服务器不被误判。"""
        c = self._client([
            {"type": "message_start",
             "message": {"model": "m", "usage": {"input_tokens": 12, "output_tokens": 0}}},
            {"type": "content_block_start", "index": 0, "content_block": {"type": "text"}},
            {"type": "content_block_delta", "index": 0,
             "delta": {"type": "text_delta", "text": "hello"}},
        ])
        response = c.chat_stream(messages=[Message(role="user", content="hi")], max_tokens=100)
        assert response.get_text() == "hello"
        assert response.stop_reason == ""
