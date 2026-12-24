"""统一错误 taxonomy（core/llm/errors.py）单元测试。

覆盖 classify_llm_error 的 kind 判定、429 语义细分、retry-after 提取，
以及 format_llm_error 与 transport.should_retry 的兼容行为。
"""

from unittest.mock import MagicMock

import httpx
import pytest

from core.llm import LLMResponse, TextBlock
from core.llm.errors import (
    LLMErrorInfo,
    StreamErrorEvent,
    classify_llm_error,
    format_llm_error,
)
from core.output_sink import OutputSink


def _http_error(status: int, body: str = "", headers: dict | None = None) -> httpx.HTTPStatusError:
    req = httpx.Request("POST", "http://x")
    resp = httpx.Response(status_code=status, request=req)
    if body:
        resp._content = body.encode("utf-8")
    if headers:
        resp.headers.update(headers)
    return httpx.HTTPStatusError(f"HTTP {status}", request=req, response=resp)


class TestClassifyNetwork:
    """网络类错误 → timeout / connection，可重试。"""

    def test_connect_timeout(self):
        info = classify_llm_error(httpx.ConnectTimeout("t"))
        assert info.kind == "timeout" and info.should_retry is True
        assert "超时" in info.message

    def test_read_timeout(self):
        info = classify_llm_error(httpx.ReadTimeout("t"))
        assert info.kind == "timeout" and info.should_retry is True

    def test_generic_timeout(self):
        info = classify_llm_error(httpx.TimeoutException("t"))
        assert info.kind == "timeout" and info.should_retry is True

    def test_connect_error(self):
        info = classify_llm_error(httpx.ConnectError("c"))
        assert info.kind == "connection" and info.should_retry is True
        assert "连接失败" in info.message

    def test_network_error(self):
        info = classify_llm_error(httpx.NetworkError("n"))
        assert info.kind == "connection" and info.should_retry is True

    def test_generic_transport_error(self):
        info = classify_llm_error(httpx.TransportError("t"))
        assert info.kind == "connection" and info.should_retry is True

    def test_stream_error_event_transient(self):
        info = classify_llm_error(StreamErrorEvent("sse error"))
        assert info.kind == "server" and info.should_retry is True


class TestClassifyHTTP:
    """HTTP 状态码 → 语义 kind。"""

    def test_401_auth(self):
        info = classify_llm_error(_http_error(401))
        assert info.kind == "auth" and info.should_retry is False
        assert info.status_code == 401

    def test_403_auth(self):
        info = classify_llm_error(_http_error(403))
        assert info.kind == "auth" and info.should_retry is False

    def test_402_quota(self):
        info = classify_llm_error(_http_error(402))
        assert info.kind == "quota" and info.should_retry is False

    def test_413_context_length(self):
        info = classify_llm_error(_http_error(413))
        assert info.kind == "context_length" and info.should_retry is False

    def test_5xx_server_retryable(self):
        for status in (500, 502, 503, 504):
            info = classify_llm_error(_http_error(status))
            assert info.kind == "server" and info.should_retry is True, status

    def test_5xx_message_keeps_full_reason(self):
        """5xx 上游原因不再截到 200 字符（半句 JSON 不可读）。"""
        import json as _json

        detail = "Service is busy. " + "x" * 400 + " end."
        body = _json.dumps(
            {"type": "error", "error": {"type": "api_error", "message": detail}}
        )
        info = classify_llm_error(_http_error(500, body))
        assert "LLM 服务器错误 (HTTP 500)" in info.message
        assert detail in info.message

    @pytest.mark.parametrize("body", [
        '{"error": {"message": "Invalid role: system"}}',
        '{"error": {"message": "system role is not supported"}}',
        '{"error": {"message": "System messages are not allowed"}}',
        '{"error": {"message": "System message must be at the beginning."}}',
        # vLLM / pydantic 枚举校验形状（DGX 后端实测）
        '{"error": {"message": "1 validation error: Input should be \'user\' or '
        '\'assistant\', input: \'system\'"}}',
    ])
    def test_400_mid_system_unsupported(self, body):
        """不支持中途 system 的模型：明确报错、不重试（设计 5.10.11）。"""
        info = classify_llm_error(_http_error(400, body))
        assert info.kind == "bad_request"
        assert info.should_retry is False
        assert info.error_type == "mid_system_unsupported"
        assert "不支持中途 system" in info.message

    def test_400_system_mention_without_rejection_stays_generic(self):
        info = classify_llm_error(_http_error(400, '{"error": {"message": "bad system prompt"}}'))
        assert info.error_type != "mid_system_unsupported"

    def test_400_bad_request(self):
        info = classify_llm_error(_http_error(400, "bad body"))
        assert info.kind == "bad_request" and info.should_retry is False
        assert "bad body" in info.message

    def test_unknown_status(self):
        info = classify_llm_error(_http_error(418))
        assert info.kind == "bad_request" and info.should_retry is False

    def test_generic_exception(self):
        info = classify_llm_error(ValueError("boom"))
        assert info.kind == "unknown" and info.should_retry is False
        assert "boom" in info.message


class Test429Subclassification:
    """429 语义细分：quota 不可重试 / rate_limit 可重试 / 未知默认重试。"""

    @pytest.mark.parametrize("body", [
        '{"error": {"type": "insufficient_quota"}}',
        '{"error": {"code": "quota_exceeded"}}',
        '{"type": "billing_hard_limit_reached"}',
        '余额不足，请充值',
        'exceeded your current quota',
    ])
    def test_non_retryable_quota(self, body):
        info = classify_llm_error(_http_error(429, body))
        assert info.kind == "quota", body
        assert info.should_retry is False, body
        assert "配额" in info.message or "余额" in info.message

    @pytest.mark.parametrize("body", [
        '{"error": {"type": "rate_limit_exceeded"}}',
        '{"error": {"code": "too_many_requests"}}',
        '{"error": {"code": "overloaded_error"}}',
        '请求过于频繁，请稍后再试',
        'rate limit reached',
    ])
    def test_retryable_rate_limit(self, body):
        info = classify_llm_error(_http_error(429, body))
        assert info.kind == "rate_limit", body
        assert info.should_retry is True, body

    def test_unknown_429_defaults_to_retry(self):
        info = classify_llm_error(_http_error(429, '{"unrelated": true}'))
        assert info.kind == "rate_limit"
        assert info.should_retry is True

    def test_429_empty_body_defaults_to_retry(self):
        info = classify_llm_error(_http_error(429))
        assert info.should_retry is True

    def test_429_type_and_code_extracted(self):
        info = classify_llm_error(_http_error(429, '{"error": {"type": "insufficient_quota", "code": "billing"}}'))
        assert info.error_type == "insufficient_quota"
        assert info.error_code == "billing"


class Test429MessageDetail:
    """429 文案附带上游错误消息（error.message > message > _raw > 原文）。"""

    def test_rate_limit_message_includes_upstream_message(self):
        body = '{"error": {"type": "rate_limit_error", "message": "Rate limit reached for gpt-4o: please try again in 2s"}}'
        info = classify_llm_error(_http_error(429, body))
        assert info.kind == "rate_limit"
        assert "请求过于频繁" in info.message
        assert "Rate limit reached for gpt-4o" in info.message

    def test_quota_message_includes_upstream_message(self):
        body = '{"error": {"type": "insufficient_quota", "message": "You exceeded your current quota"}}'
        info = classify_llm_error(_http_error(429, body))
        assert info.kind == "quota"
        assert "配额" in info.message
        assert "You exceeded your current quota" in info.message

    def test_top_level_message_fallback(self):
        info = classify_llm_error(_http_error(429, '{"message": "too many requests"}'))
        assert "too many requests" in info.message

    def test_raw_wrapper_unwrapped(self):
        # 非 JSON 上游响应经 transport 包装为 {"_raw": ...}，展示时还原原文
        info = classify_llm_error(_http_error(429, '{"_raw": "Too Many Requests"}'))
        assert "Too Many Requests" in info.message
        assert "_raw" not in info.message

    def test_non_json_body_falls_back_to_raw_text(self):
        info = classify_llm_error(_http_error(429, "Too Many Requests"))
        assert "Too Many Requests" in info.message

    def test_long_message_truncated_to_200(self):
        import json as _json
        body = _json.dumps({"error": {"message": "x" * 500}})
        info = classify_llm_error(_http_error(429, body))
        assert "x" * 200 in info.message
        assert "x" * 201 not in info.message

    def test_empty_body_no_trailing_colon(self):
        info = classify_llm_error(_http_error(429))
        assert info.message == "LLM API 请求过于频繁 (HTTP 429)，上游限流"


class TestRetryAfter:
    """Retry-After 提取：优先头，其次响应体。"""

    def test_from_header(self):
        info = classify_llm_error(_http_error(429, '{"error": {"type": "rate_limit_exceeded"}}', {"retry-after": "3"}))
        assert info.retry_after_s == 3.0

    def test_from_body_error_object(self):
        info = classify_llm_error(_http_error(429, '{"error": {"type": "rate_limit_exceeded", "retry_after": 7}}'))
        assert info.retry_after_s == 7.0

    def test_header_wins_over_body(self):
        info = classify_llm_error(_http_error(429, '{"error": {"retry_after": 7}}', {"retry-after": "2"}))
        assert info.retry_after_s == 2.0

    def test_invalid_retry_after_ignored(self):
        info = classify_llm_error(_http_error(429, '{"error": {"retry_after": "abc"}}'))
        assert info.retry_after_s is None

    def test_retry_after_is_clamped(self):
        zero = classify_llm_error(_http_error(429, "", {"retry-after": "0"}))
        assert zero.retry_after_s == 1.0
        huge = classify_llm_error(_http_error(429, "", {"retry-after": "86400"}))
        assert huge.retry_after_s == 60.0


class TestFormatAndTransport:
    """format_llm_error 兼容 + transport.should_retry 语义。"""

    def test_format_network_error_compat(self):
        assert "超时" in format_llm_error(httpx.ConnectTimeout("t"))
        assert "连接失败" in format_llm_error(httpx.ConnectError("c"))

    def test_format_http_error_compat(self):
        assert "认证失败" in format_llm_error(_http_error(401))
        assert "服务器错误" in format_llm_error(_http_error(503))

    def test_format_quota_message(self):
        msg = format_llm_error(_http_error(429, '{"error": {"type": "insufficient_quota"}}'))
        assert "配额" in msg

    def test_format_generic(self):
        assert "boom" in format_llm_error(ValueError("boom"))

    def test_format_via_package_reexport(self):
        from core.llm import format_llm_error as pkg_fmt
        from core.llm.errors import format_llm_error as errors_fmt
        assert pkg_fmt(httpx.ConnectTimeout("t")) == errors_fmt(httpx.ConnectTimeout("t"))

    def test_should_retry_semantic_429(self):
        from core.llm.transport import HttpTransport
        t = HttpTransport()
        assert t.should_retry(429) is True
        assert t.should_retry(429, "余额不足") is False
        assert t.should_retry(429, '{"error": {"type": "rate_limit_exceeded"}}') is True
        assert t.should_retry(500) is True
        assert t.should_retry(401) is False
        assert t.should_retry(200) is False

    def test_llm_error_info_public(self):
        assert LLMErrorInfo(kind="quota", should_retry=False).kind == "quota"


class TestRunnerStreamingRetry:
    """Runner 流式三态：quota 立即放弃 / rate_limit 退避重试。"""

    @staticmethod
    def _always_raise(exc):
        def impl(**kw):
            raise exc
        return impl

    def _make_runner(self, chat_stream_impl, monkeypatch):
        from core.session_runner_runtime.executor import TurnExecutor
        agent = MagicMock()
        agent.client = MagicMock()
        agent.client.base_url = "http://fake"
        agent.client.chat_stream.side_effect = chat_stream_impl
        agent.sink = OutputSink()
        agent._stopped = False
        agent._session_id = "sess"
        agent.tool_schemas = []
        runner = TurnExecutor(agent)
        runner._prepare_messages_for_llm = MagicMock(return_value=[])
        # 重试退避 sleep 置空，避免真实等待
        monkeypatch.setattr("core.session_runner_runtime.executor.time.sleep", lambda *a, **k: None)
        return runner, agent

    def test_quota_429_gives_up_immediately(self, monkeypatch):
        """quota 429 第 1 次调用即放弃，不再 3 次重试。"""
        runner, agent = self._make_runner(
            self._always_raise(_http_error(429, '{"error": {"type": "insufficient_quota"}}')),
            monkeypatch,
        )
        with pytest.raises(RuntimeError, match="配额"):
            runner._call_llm_streaming("sys")
        assert agent.client.chat_stream.call_count == 1

    def test_rate_limit_retries_then_succeeds(self, monkeypatch):
        """rate_limit 429 重试后成功。"""
        calls = {"n": 0}

        def impl(**kw):
            calls["n"] += 1
            if calls["n"] < 2:
                raise _http_error(429, '{"error": {"type": "rate_limit_exceeded"}}')
            return LLMResponse(content=[TextBlock(text="ok")], stop_reason="end_turn")

        runner, agent = self._make_runner(impl, monkeypatch)
        resp = runner._call_llm_streaming("sys")
        assert resp.get_text() == "ok"
        assert calls["n"] == 2

    def test_rate_limit_exhausted_raises(self, monkeypatch):
        """rate_limit 429 持续失败至上限后抛出 RuntimeError。"""
        runner, agent = self._make_runner(
            self._always_raise(_http_error(429, '{"error": {"type": "rate_limit_exceeded"}}')),
            monkeypatch,
        )
        with pytest.raises(RuntimeError, match="限流"):
            runner._call_llm_streaming("sys")
        # max_retries=3 → 共 4 次调用（3 次退避重试 + 最终失败）
        assert agent.client.chat_stream.call_count == 4

    def test_network_error_retries(self, monkeypatch):
        """网络错误（瞬态）重试。"""
        calls = {"n": 0}

        def impl(**kw):
            calls["n"] += 1
            if calls["n"] < 2:
                raise httpx.ConnectError("boom")
            return LLMResponse(content=[TextBlock(text="ok")], stop_reason="end_turn")

        runner, agent = self._make_runner(impl, monkeypatch)
        resp = runner._call_llm_streaming("sys")
        assert resp.get_text() == "ok"
        assert calls["n"] == 2


class TestRetryAfterCap:
    """P1-19 回归：Retry-After（classify 提取的 retry_after_s）必须有上限。

    此前 transport 对 info.retry_after_s 直接使用，服务端给多大睡多久——
    _MAX_DELAY 上限只在指数退避分支生效，在这条路径上形同虚设。
    """

    @staticmethod
    def _transport_with_recorder(delays):
        from core.llm.transport import HttpTransport

        t = HttpTransport()
        t.interruptible_sleep = lambda duration, stop_check=None: delays.append(duration)
        return t

    def test_retry_after_capped_at_max_delay(self):
        from core.llm.transport import _MAX_DELAY

        delays = []
        t = self._transport_with_recorder(delays)
        calls = {"n": 0}

        def operation():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_error(
                    429,
                    '{"error": {"type": "rate_limit_exceeded"}}',
                    {"retry-after": "99999"},
                )
            return "ok"

        assert t.with_retry(operation, max_retries=2) == "ok"
        assert delays, "应发生一次重试等待"
        assert _MAX_DELAY <= delays[0] <= _MAX_DELAY + 0.5

    def test_normal_retry_after_respected(self):
        delays = []
        t = self._transport_with_recorder(delays)
        calls = {"n": 0}

        def operation():
            calls["n"] += 1
            if calls["n"] == 1:
                raise _http_error(
                    429,
                    '{"error": {"type": "rate_limit_exceeded"}}',
                    {"retry-after": "2"},
                )
            return "ok"

        assert t.with_retry(operation, max_retries=2) == "ok"
        assert 2.0 <= delays[0] <= 2.5
