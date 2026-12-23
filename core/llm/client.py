"""LLMClient - provider-agnostic LLM API client.

Ties together Adapter (protocol translation), HttpTransport (HTTP), and
BlockAssembler (stream accumulation). Provides the public API:
- chat()          — non-streaming
- chat_stream()   — streaming with callbacks
- chat_structured() — forced tool use for structured output
- test_connection() — connectivity test
- close()         — resource cleanup

Usage:
    from core.llm import LLMClient, create_llm_client
    from core.config import ResolvedModel

    config = ResolvedModel(name="claude-sonnet-4-6", api_key="...", ...)
    client = create_llm_client(config)
    response = client.chat(messages, system="You are helpful")
"""

from __future__ import annotations

import json
import logging
import os
import re
from typing import Any, Callable

import httpx

from core.config import ResolvedModel
from core.llm.adapter import Adapter
from core.llm.assembler import BlockAssembler
from core.llm.errors import StreamErrorEvent, format_llm_error
from core.llm.transport import HttpTransport
from core.llm.types import (
    LLMResponse,
    Message,
    ReasoningBlock,
    StreamChunk,
    TextBlock,
    ToolCallBlock,
)

logger = logging.getLogger(__name__)

# 非流式调用的重试总时长上限（秒）：限制「重试」的累计时长，避免网络持续抖动时
# 多次重试叠加到几十分钟。判定点在两次重试之间，不会打断单次进行中的请求。
# 环境变量 CILI_LLM_TOTAL_RETRY_TIMEOUT 覆盖；设为 0 表示不限制。
# 流式路径（chat_stream）由上层 base_agent 统一管理重试（max_retries=0），
# 该上限对其无意义，故只接在 chat() 上。
_TOTAL_RETRY_TIMEOUT_S = float(os.environ.get("CILI_LLM_TOTAL_RETRY_TIMEOUT", "300"))


_TRUNCATION_STOP_REASONS = ("length", "max_tokens")


def _extract_json_dict(text: str) -> dict | None:
    """尽力从模型正文中解析 JSON 对象。

    end_turn 兜底：模型未调用工具但直接在正文输出 JSON（小模型/工具调用异常时
    常见）。依次尝试整段解析、去掉 markdown 围栏后解析、取最外层 {...} 子串解析。
    """
    stripped = text.strip()
    candidates = [stripped]
    if stripped.startswith("```"):
        stripped = re.sub(r"^```[a-zA-Z]*\s*\n?", "", stripped)
        stripped = re.sub(r"\n?\s*```$", "", stripped)
        candidates.append(stripped.strip())
    m = re.search(r"\{.*\}", text, re.DOTALL)
    if m:
        candidates.append(m.group(0))
    for c in candidates:
        try:
            parsed = json.loads(c)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    if m:
        repaired = _repair_truncated_json(m.group(0))
        if repaired is not None:
            return repaired
    return None


def _iter_unquoted(text: str):
    """逐字符产出仅在 JSON 字符串外看到的位置与字符（字符串/转义内容跳过）。"""
    i = 0
    n = len(text)
    while i < n:
        c = text[i]
        if c == '"':
            i += 1
            while i < n:
                ch = text[i]
                if ch == "\\":
                    i += 2
                    continue
                if ch == '"':
                    i += 1
                    break
                i += 1
            continue
        yield i, c
        i += 1


def _balance_close(text: str) -> str | None:
    """补齐未闭合的 {} 与 []；若截断点非法（闭合多于开启）返回 None。"""
    stack: list[str] = []
    pairs = {"}": "{", "]": "["}
    for _i, c in _iter_unquoted(text):
        if c in "{[":
            stack.append(c)
        elif c in "}]":
            if not stack or stack[-1] != pairs[c]:
                return None
            stack.pop()
    for opener in reversed(stack):
        text += "}" if opener == "{" else "]"
    return text


def _cut_positions(text: str, cap: int = 40) -> list[int]:
    """可作为安全截断点的位置（从后往前）：每个完整 } 或 ] 之后。"""
    positions = [i + 1 for i, c in _iter_unquoted(text) if c in "}]"]
    positions.reverse()
    return positions[:cap]


def _repair_truncated_json(text: str) -> dict | None:
    """修复被 token 截断的结构化输出 JSON。

    截断点可能在字符串中间、元素中间或元素结束后缺闭合括号。策略：从后往前
    尝试候选截断点（最近的完整元素边界），补齐闭合括号后解析，取第一个能解析
    的 dict。截断只发生在尾部，因此最多丢弃末尾不完整的元素，前面已完成的
    元素全部保留。
    """
    for cut in [len(text)] + _cut_positions(text):
        repaired = _balance_close(text[:cut])
        if repaired is None:
            continue
        try:
            parsed = json.loads(repaired)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


class LLMClient:
    """Provider-agnostic LLM client.

    Delegates wire-format handling to the Adapter and HTTP transport to
    HttpTransport. Accumulates streaming responses via BlockAssembler.
    """

    def __init__(
        self,
        adapter: Adapter,
        transport: HttpTransport,
        config: ResolvedModel,
        sensitive_dir: str | os.PathLike | None = None,
    ):
        """Initialize client.

        Args:
            adapter: Provider adapter (AnthropicAdapter or OpenAIAdapter)
            transport: HTTP transport layer
            config: Model configuration
            sensitive_dir: 工作区 ``.cili`` 目录；给了则上行请求过敏感词替换
        """
        self.adapter = adapter
        self.transport = transport
        self.config = config
        self.sensitive_dir = sensitive_dir
        self.model_name = config.name
        self.max_tokens = config.max_output_tokens

        # OAuth（SIWC）：token 在请求时解析（不在构造期联网）
        self._oauth_credential = (
            getattr(config, "credential", "")
            if getattr(config, "auth_type", "") == "oauth"
            else ""
        )
        self._oauth_force_refresh = False

        # Expose base_url for error formatting (backward compat)
        self.base_url = config.base_url

    def _sensitive_view(self, messages: list[Message], system: str | list[str]):
        """上行副本过敏感词替换；无配置时原样返回（不复制、不遍历）。"""
        if not self.sensitive_dir:
            return messages, system
        from core.security.sensitive_words import redact_messages

        return redact_messages(messages, system, self.sensitive_dir)

    def _request_headers(self, session_id: str) -> dict[str, str]:
        """构造请求头；OAuth 链路在此注入 Bearer token（执行线程内解析）。"""
        headers = self.adapter.build_request_headers(session_id=session_id)
        if getattr(self, "_oauth_credential", ""):
            headers["Authorization"] = f"Bearer {self._oauth_access_token()}"
        return headers

    def _oauth_access_token(self) -> str:
        from core.llm.chatgpt_oauth import get_access_token

        token = get_access_token(
            self._oauth_credential,
            force_refresh=getattr(self, "_oauth_force_refresh", False),
        )
        self._oauth_force_refresh = False
        return token

    def chat(
        self,
        messages: list[Message],
        system: str | list[str] = "",
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        session_id: str = "",
        timeout: httpx.Timeout | None = None,
        include: list[str] | None = None,
    ) -> LLMResponse:
        """Non-streaming LLM call.

        Args:
            messages: Conversation messages (list[Message])
            system: System prompt (str or list[str] with DYNAMIC_BOUNDARY)
            tools: Tool schemas
            max_tokens: Override default max_tokens
            session_id: Optional session ID for proxy routing
            timeout: Optional per-phase timeout override for this call

        Returns:
            LLMResponse with content blocks, stop_reason, usage

        Raises:
            httpx.HTTPStatusError: On API error
            httpx.TransportError: On network error
        """
        if getattr(self.adapter, "requires_streaming", False) is True:
            return self.chat_stream(
                messages=messages,
                system=system,
                tools=tools,
                max_tokens=max_tokens,
                session_id=session_id,
                timeout=timeout,
                max_retries=2,
                include=include,
            )

        max_tokens = max_tokens or self.max_tokens
        messages, system = self._sensitive_view(messages, system)
        body = self.adapter.serialize(
            messages=messages,
            system=system,
            tools=tools,
            model=self.model_name,
            max_tokens=max_tokens,
            stream=False,
            session_id=session_id,
            include=include,
        )
        url = self.adapter.api_url

        def do_request():
            headers = self._request_headers(session_id)
            status, resp_headers, data, raw_body = self.transport.post(
                url, headers, body, timeout=timeout
            )
            if status >= 400:
                # Raise for retry logic。用公开的 content= 构造，不直接写私有
                # resp._content；错误体保留供应商原文，供错误分类与 Retry-After 解析。
                resp = httpx.Response(
                    status_code=status,
                    content=raw_body,
                    request=httpx.Request("POST", url),
                )
                resp.headers.update(resp_headers)
                raise httpx.HTTPStatusError(
                    f"HTTP {status}", request=resp.request, response=resp
                )
            return data

        try:
            data = self.transport.with_retry(do_request, total_timeout=_TOTAL_RETRY_TIMEOUT_S or None)
        except httpx.HTTPStatusError as e:
            # OAuth: 401 强制刷新一次并重试（headers 在闭包内重建，拿到新 token）
            if getattr(self, "_oauth_credential", "") and e.response.status_code == 401:
                self._oauth_force_refresh = True
                data = self.transport.with_retry(do_request, total_timeout=_TOTAL_RETRY_TIMEOUT_S or None)
            else:
                raise
        content_blocks, stop_reason, usage = self.adapter.parse_response(data)

        return LLMResponse(
            content=content_blocks,
            stop_reason=stop_reason,
            usage=usage,
            model=str(data.get("model") or self.model_name),
        )

    def chat_stream(
        self,
        messages: list[Message],
        system: str | list[str] = "",
        tools: list[dict[str, Any]] | None = None,
        max_tokens: int | None = None,
        on_chunk: Callable[[StreamChunk], None] | None = None,
        on_text: Callable[[str], None] | None = None,
        on_thinking: Callable[[str], None] | None = None,
        on_tool_call: Callable[[ToolCallBlock], None] | None = None,
        stop_check: Callable[[], bool] | None = None,
        session_id: str = "",
        timeout: httpx.Timeout | None = None,
        max_retries: int = 0,
        include: list[str] | None = None,
    ) -> LLMResponse:
        """Streaming LLM call with callbacks.

        The stream is translated by the adapter into neutral StreamChunks,
        accumulated by the BlockAssembler, and dispatched to callbacks.

        Args:
            messages: Conversation messages (list[Message])
            system: System prompt (str or list[str] with DYNAMIC_BOUNDARY)
            tools: Tool schemas
            max_tokens: Override default max_tokens
            on_chunk: Called for every StreamChunk (low-level)
            on_text: Called for text deltas (high-level)
            on_thinking: Called for reasoning deltas (high-level)
            on_tool_call: Called when a new tool call block starts
            stop_check: If returns True, stream is interrupted
            session_id: Optional session ID for proxy routing
            timeout: Optional per-phase timeout override for this call

        Returns:
            LLMResponse with assembled content blocks

        Raises:
            StreamErrorEvent: 流结束后未收到 finish chunk 且无有效内容/usage（视为截断，供上层重试）
        """
        max_tokens = max_tokens or self.max_tokens
        messages, system = self._sensitive_view(messages, system)
        body = self.adapter.serialize(
            messages=messages,
            system=system,
            tools=tools,
            model=self.model_name,
            max_tokens=max_tokens,
            stream=True,
            session_id=session_id,
            include=include,
        )
        url = self.adapter.api_url
        assembler = BlockAssembler()

        def do_stream():
            """Execute streaming request and process chunks."""
            headers = self._request_headers(session_id)
            assembler.reset()  # Reset on retry to avoid duplicate data
            events = self.transport.stream(url, headers, body, stop_check=stop_check, timeout=timeout)
            # Pass entire event iterator to translate_stream so it maintains
            # state (tool_call_indices, etc.) across events.
            for chunk in self.adapter.translate_stream(events):
                # Dispatch to low-level callback
                if on_chunk:
                    on_chunk(chunk)

                # Dispatch to high-level callbacks
                if chunk.type == "text_delta" and on_text:
                    on_text(chunk.data.get("text", ""))
                elif chunk.type == "reasoning_delta" and on_thinking:
                    on_thinking(chunk.data.get("text", ""))

                # Accumulate
                assembler.push(chunk)

            return assembler

        def run_once(retries: int) -> None:
            # 交互式流式由上层管理重试（max_retries=0）；chat() 转流式时传 2
            self.transport.with_retry(
                do_stream,
                stop_check=stop_check,
                max_retries=retries,
            )

        try:
            run_once(max_retries)
        except httpx.HTTPStatusError as e:
            # OAuth: 401 强制刷新一次并重试（401 发生在流开始前，无已发数据）
            if getattr(self, "_oauth_credential", "") and e.response.status_code == 401:
                self._oauth_force_refresh = True
                run_once(0)
            else:
                raise

        # 流结束未收到 finish chunk：无内容、usage 全 0、或只有残缺 reasoning
        # 都说明连接被静默截断（例如上游思考中途断开），抛瞬态流错误供上层重试；
        # 有正文/工具调用且带 usage 的兼容服务器不误判。
        if not assembler.finished:
            usage = assembler.usage
            usage_missing = not (
                usage.input_tokens
                or usage.output_tokens
                or usage.cache_read_tokens
                or usage.cache_write_tokens
            )
            only_reasoning = bool(assembler.blocks) and all(
                isinstance(block, ReasoningBlock) for block in assembler.blocks
            )
            if not assembler.blocks or usage_missing or only_reasoning:
                raise StreamErrorEvent("LLM 流结束但未收到完成信号（可能被截断），请重试")

        # Notify about completed tool calls
        if on_tool_call:
            for block in assembler.get_tool_calls():
                on_tool_call(block)

        return LLMResponse(
            content=assembler.blocks,
            stop_reason=assembler.stop_reason,
            usage=assembler.usage,
            model=assembler.model or self.model_name,
        )

    def chat_structured(
        self,
        messages: list[Message],
        system: str | list[str] = "",
        output_schema: dict[str, Any] | None = None,
        tool_name: str = "output",
        max_tokens: int | None = None,
    ) -> dict[str, Any]:
        """Force structured output via tool use.

        Sends a single tool with the output schema and parses the tool
        call arguments as the structured result.

        Args:
            messages: Conversation messages
            system: System prompt (str or list[str] with DYNAMIC_BOUNDARY)
            output_schema: JSON Schema for expected output
            tool_name: Name of the synthetic tool
            max_tokens: Override default max_tokens

        Returns:
            Parsed arguments dict from the tool call

        Raises:
            ValueError: If no tool call is returned
        """
        if not output_schema:
            raise ValueError("output_schema is required for structured output")

        tools = [{
            "name": tool_name,
            "description": "Output structured result",
            "input_schema": output_schema,
        }]

        response = self.chat(
            messages=messages,
            system=system,
            tools=tools,
            max_tokens=max_tokens,
        )
        try:
            return self._parse_tool_args(response)
        except ValueError as e:
            retry_tokens = self._retry_budget(response, max_tokens or self.max_tokens)
            if retry_tokens is None:
                # 坏 JSON 是偶发输出问题，同样的请求可能成功；
                # 截断则是确定性失败，重投必然再截一次 —— 只在能抬预算时重试。
                raise
            logger.warning(
                "structured output parse failed (%s), retrying with max_tokens=%s: %s",
                response.stop_reason or "?", retry_tokens, e,
            )
            response = self.chat(
                messages=messages,
                system=system,
                tools=tools,
                max_tokens=retry_tokens,
            )
            return self._parse_tool_args(response)

    def _retry_budget(self, response: LLMResponse, used: int) -> int | None:
        """解析失败后的重试预算；None 表示不值得重试。

        截断（stop_reason=length/max_tokens，或输出已顶到上限）是确定性的：
        同样的输入与预算必然再次截断。只有在还能抬预算时才重试，否则直接
        抛出真实原因，而不是白等一个完整往返。
        """
        truncated = response.stop_reason in _TRUNCATION_STOP_REASONS or (
            bool(response.usage) and used > 0 and response.usage.output_tokens >= used
        )
        if not truncated:
            return used
        raised = min(used * 2, self.max_tokens)
        return raised if raised > used else None

    def _parse_tool_args(self, response: LLMResponse) -> dict[str, Any]:
        """从响应中提取工具调用参数并解析 JSON（失败时附带出错位置片段便于诊断）。

        end_turn 兜底：模型未调用工具但正文含 JSON 时（如直接输出
        '{"ops": [...]}'），尽力解析正文，避免提取/整合整段失败退化。
        """
        tool_calls = [b for b in response.content if isinstance(b, ToolCallBlock)]
        if tool_calls:
            args = tool_calls[0].arguments or ""
            if not args:
                return {}
            try:
                return json.loads(args)
            except json.JSONDecodeError as e:
                repaired = _repair_truncated_json(args)
                if repaired is not None:
                    logger.warning("truncated structured output repaired near %r", args[max(0, e.pos - 60):e.pos + 60])
                    return repaired
                snippet = args[max(0, e.pos - 60):e.pos + 60]
                raise ValueError(f"Failed to parse structured output: {e} near {snippet!r}")

        text = "\n".join(b.text for b in response.content if isinstance(b, TextBlock))
        parsed = _extract_json_dict(text) if text.strip() else None
        if parsed is not None:
            return parsed
        raise ValueError(f"Expected tool call but got stop_reason={response.stop_reason}")

    def test_connection(self) -> tuple[bool, str]:
        """Test API connection with a minimal request.

        Returns:
            (success, message) tuple
        """
        try:
            # 连接探测只验证连通性，不需要生成空间：小上限同时让 Anthropic
            # 适配器跳过 thinking 参数（budget < 1024 不发）。这是探测专用，
            # 不属于任务级输出上限。
            self.chat(
                messages=[Message(role="user", content="Hi")],
                max_tokens=10,
            )
            return True, f"连接成功，模型: {self.model_name}"
        except Exception as e:
            error_msg = format_llm_error(e, self.config.base_url)
            return False, error_msg

    def close(self) -> None:
        """Close the client and release resources."""
        self.transport.close()


def create_llm_client(
    config: ResolvedModel,
    sensitive_dir: str | os.PathLike | None = None,
) -> LLMClient:
    """Factory function to create an LLMClient from ResolvedModel.

    Auto-detects the provider based on protocol:
    - "anthropic"       → AnthropicAdapter
    - "openai"          → OpenAIAdapter (Chat Completions；兼容第三方网关)
    - "openai-compatible" → OpenAIAdapter（别名）
    - "openai-responses"  → OpenAIResponsesAdapter

    Args:
        config: Model configuration
        sensitive_dir: 工作区 ``.cili`` 目录；给了则上行请求过敏感词替换

    Returns:
        Configured LLMClient

    Raises:
        ValueError: If protocol is not supported
    """
    from core.llm.anthropic import AnthropicAdapter
    from core.llm.openai import OpenAIAdapter
    from core.llm.openai_responses import OpenAIResponsesAdapter

    if getattr(config, "auth_type", "") == "oauth":
        from core.llm.chatgpt_oauth import assert_oauth_endpoint
        assert_oauth_endpoint(config)

    protocol = config.protocol.lower()

    if protocol == "anthropic":
        adapter = AnthropicAdapter(config)
    elif protocol in ("openai", "openai-compatible"):
        adapter = OpenAIAdapter(config)
    elif protocol == "openai-responses":
        adapter = OpenAIResponsesAdapter(config)
    else:
        raise ValueError(f"Unsupported protocol: {protocol}")

    transport = HttpTransport()
    return LLMClient(adapter=adapter, transport=transport, config=config, sensitive_dir=sensitive_dir)
