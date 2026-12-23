"""Adapter abstract base class for LLM providers.

Adapters handle provider-specific:
- Request serialization (Message → wire format)
- Response deserialization (wire format → ContentBlock)
- Streaming translation (SSE events → StreamChunk)

This separation allows the LLMClient to be provider-agnostic.
"""

from __future__ import annotations

import logging
from abc import ABC, abstractmethod
from typing import Any, Iterable
from urllib.parse import urlparse

from core.config import ResolvedModel
from core.llm.server_presets import BACKEND_SESSION_HEADERS, preset_headers
from core.llm.types import (
    ContentBlock,
    Message,
    ReasoningBlock,
    StreamChunk,
    TextBlock,
    ToolCallBlock,
    UsageData,
)

logger = logging.getLogger(__name__)

_SESSION_ID_PLACEHOLDER = "{session_id}"


def merge_consecutive_same_role(messages: list[Message]) -> list[Message]:
    """Merge consecutive messages with the same role into one.

    Required by OpenAI API and Bedrock (which reject consecutive same-role
    messages). Anthropic 1P API auto-merges, but we normalize anyway for
    consistency across all providers.

    Merging rules:
    - Both string content → concatenate with "\\n\\n"
    - Both list content → concatenate block lists
    - Mixed (str + list) → convert string to TextBlock, then merge lists
    """
    if not messages:
        return messages

    def _has_tool_calls(content: str | list[ContentBlock]) -> bool:
        """判断消息内容是否含 tool_call 块。"""
        return isinstance(content, list) and any(
            isinstance(b, ToolCallBlock) for b in content
        )

    def _has_reasoning(content: str | list[ContentBlock]) -> bool:
        """判断消息内容是否含 thinking 块。"""
        return isinstance(content, list) and any(
            isinstance(b, ReasoningBlock) for b in content
        )

    merged: list[Message] = [messages[0]]

    for msg in messages[1:]:
        prev = merged[-1]
        if msg.role != prev.role:
            merged.append(msg)
            continue

        # 相邻 assistant 均含 tool_calls 时禁止合并：合并成同一回合会破坏
        # tool_use ↔ tool_result 的配对语义（L15）。其余情况照常合并。
        if (
            msg.role == "assistant"
            and _has_tool_calls(prev.content)
            and _has_tool_calls(msg.content)
        ):
            merged.append(msg)
            continue

        # 含思考块的 assistant 消息禁止合并：thinking 必须与 signature 原样回放，
        # 拼接会把 text 排到 thinking 前或产出多个思考块，Anthropic 直接 400。
        if msg.role == "assistant" and (
            _has_reasoning(prev.content) or _has_reasoning(msg.content)
        ):
            merged.append(msg)
            continue

        # Same role — merge content
        prev_content = prev.content
        cur_content = msg.content

        if isinstance(prev_content, str) and isinstance(cur_content, str):
            new_msg = Message(role=prev.role, content=prev_content + "\n\n" + cur_content)
        elif isinstance(prev_content, list) and isinstance(cur_content, list):
            new_msg = Message(role=prev.role, content=list(prev_content) + list(cur_content))
        elif isinstance(prev_content, str) and isinstance(cur_content, list):
            blocks = [TextBlock(text=prev_content)] + list(cur_content)
            new_msg = Message(role=prev.role, content=blocks)
        elif isinstance(prev_content, list) and isinstance(cur_content, str):
            blocks = list(prev_content) + [TextBlock(text=cur_content)]
            new_msg = Message(role=prev.role, content=blocks)
        else:
            # Fallback: keep separate (shouldn't happen)
            merged.append(msg)
            continue

        # 保留元数据（L15）：合并前取先出现的值，避免 provider/model/usage/
        # stop_reason 丢失（usage 两段都非空时按数值相加）。
        new_msg.provider = prev.provider or msg.provider
        new_msg.model = prev.model or msg.model
        new_msg.stop_reason = prev.stop_reason or msg.stop_reason
        if prev.usage and msg.usage:
            pu, mu = prev.usage, msg.usage
            new_msg.usage = UsageData(
                input_tokens=pu.input_tokens + mu.input_tokens,
                output_tokens=pu.output_tokens + mu.output_tokens,
                cache_read_tokens=pu.cache_read_tokens + mu.cache_read_tokens,
                cache_write_tokens=pu.cache_write_tokens + mu.cache_write_tokens,
            )
        else:
            new_msg.usage = prev.usage or msg.usage
        merged[-1] = new_msg

    return merged


def join_api_url(base_url: str, path: str) -> str:
    """拼接 base_url 与 API 路径，重复的路径段自动合并。

    厂商文档普遍把 /v1 写进 base_url（OpenAI SDK 约定），而 api_path 自带 /v1 前缀
    ——直接拼会得到 /v1/v1/...（api-inference.modelscope.cn 实测 404 page not found）。
    这里按「段对齐的最长重叠」合并：base 结尾与 path 开头重合的部分只保留一份，
    因此 /v1 与 /v1/chat 这类更长的重复前缀都能处理。
    """
    base = base_url.rstrip("/")
    base_segs = [s for s in base.split("/") if s]
    path_segs = [s for s in path.split("/") if s]

    overlap = min(len(base_segs), len(path_segs))
    while overlap > 0 and base_segs[-overlap:] != path_segs[:overlap]:
        overlap -= 1

    if overlap == 0:
        return base + path
    if overlap == len(path_segs):
        return base          # 整段 path 已在 base 里，不追加（也不留尾斜杠）
    return base + "/" + "/".join(path_segs[overlap:])


def system_blocks(system: str | list[str], *, skip_empty: bool = True) -> list[str]:
    """把 system 参数归一为文本块列表：过滤 Anthropic 专用的 DYNAMIC_BOUNDARY 标记。"""
    from core.prompt.prompt_builder import DYNAMIC_BOUNDARY

    if isinstance(system, list):
        return [s for s in system if s != DYNAMIC_BOUNDARY and (s or not skip_empty)]
    return [system] if system else []


class Adapter(ABC):
    """Abstract adapter for LLM providers.

    Each provider (Anthropic, OpenAI, etc.) implements this interface
    to handle its specific wire format and streaming protocol.
    """

    # ── Prompt cache 钩子（子类按协议覆盖；默认关闭/不处理）──────────────

    @property
    def cache_enabled(self) -> bool:
        return False

    def apply_prompt_cache(self, body: dict, system, messages, tools=None) -> None:
        """在请求体上打缓存断点；不支持该协议的适配器什么都不做。"""
        return None


    def __init__(self, config: ResolvedModel):
        """Initialize adapter with model configuration.

        Args:
            config: Model configuration (name, api_key, base_url, etc.)

        Raises:
            ValueError: 若 base_url 为空或不可解析
        """
        self.config = config
        self.base_url = config.base_url.rstrip("/")
        self._validate_base_url()

    def _validate_base_url(self) -> None:
        """校验 base_url 非空且可解析（含 scheme 与 host）。"""
        if not self.base_url:
            raise ValueError(
                f"{self.__class__.__name__}: base_url 不能为空，请在配置中设置模型地址"
            )
        parsed = urlparse(self.base_url)
        if not parsed.scheme or not parsed.netloc:
            raise ValueError(
                f"{self.__class__.__name__}: 无效的 base_url: {self.base_url!r}"
            )

    @property
    @abstractmethod
    def default_api_path(self) -> str:
        """协议默认 API 路径（如 Anthropic 的 '/v1/messages'）。"""
        ...

    @property
    def api_path(self) -> str:
        """实际 API 路径：provider 的 api_path 覆盖优先，否则用协议默认。"""
        return self.config.api_path or self.default_api_path

    @property
    def api_url(self) -> str:
        """Full API endpoint URL."""
        return join_api_url(self.base_url, self.api_path)

    def default_auth_headers(self) -> dict[str, str]:
        """auth_type="auto" 时按协议的默认认证头（子类覆盖）。

        anthropic → x-api-key；openai → Authorization: Bearer。
        """
        return {}

    @property
    def requires_streaming(self) -> bool:
        """协议是否只接受流式请求（SIWC 的 Responses 端点）；子类覆盖。"""
        return False

    def protocol_headers(self) -> dict[str, str]:
        """协议必备头（content-type / anthropic-version 等，子类覆盖）。"""
        return {}

    def build_request_headers(self, session_id: str = "") -> dict[str, str]:
        """组装请求头：auth_type 分派 + 协议头 + backend 会话头 + 显式 headers。

        - ``auth_type``：``auto`` 用子类默认认证头；``bearer``/``x-api-key`` 强制对应
          认证头（覆盖默认）；``none`` 不加认证头。
        - ``backend`` 预设会话头：值按 ``{session_id}`` 展开，无会话时整条省略。
        - 配置的 ``headers``：值支持 ``{session_id}`` 占位符，显式值覆盖预设/自动补充的同名头。
        """
        headers: dict[str, str] = {}
        auth = self.config.auth_type
        if auth != "none":
            headers.update(self.default_auth_headers())
            if auth == "bearer":
                headers["Authorization"] = f"Bearer {self.config.api_key}"
                headers.pop("x-api-key", None)
            elif auth == "x-api-key":
                headers["x-api-key"] = self.config.api_key
                headers.pop("Authorization", None)
        headers.update(self.protocol_headers())

        for name, template in BACKEND_SESSION_HEADERS.get(self.config.backend, {}).items():
            if session_id:
                headers[name] = template.replace(_SESSION_ID_PLACEHOLDER, session_id)

        # 预设静态 headers（如 Kimi / StepFun 要求的 Coding-Agent UA）；显式 headers 同名覆盖。
        for name, value in preset_headers(self.config.backend).items():
            if _SESSION_ID_PLACEHOLDER in value:
                if not session_id:
                    continue
                value = value.replace(_SESSION_ID_PLACEHOLDER, session_id)
            headers[name] = value

        for name, value in self.config.headers.items():
            if _SESSION_ID_PLACEHOLDER in value:
                if not session_id:
                    continue  # 无会话 ID 时整条省略，不发空值
                value = value.replace(_SESSION_ID_PLACEHOLDER, session_id)
            headers[name] = value
        return headers

    def build_headers(self, session_id: str = "") -> dict[str, str]:
        """Build HTTP headers for this provider（兼容旧名）。"""
        return self.build_request_headers(session_id)

    @abstractmethod
    def serialize(
        self,
        messages: list[Message],
        system: str | list[str],
        tools: list[dict[str, Any]] | None,
        model: str,
        max_tokens: int,
        stream: bool = False,
        session_id: str = "",
        include: list[str] | None = None,
    ) -> dict[str, Any]:
        """Serialize messages and parameters to wire format.

        Args:
            messages: List of messages to send
            system: System prompt (str for single block, list[str] for
                multi-block with DYNAMIC_BOUNDARY for cache scope separation)
            tools: Tool schemas (provider-specific format)
            model: Model name
            max_tokens: Maximum output tokens
            stream: Whether to enable streaming
            session_id: Optional session ID for proxy routing

        Returns:
            Request body as dict (ready for JSON serialization)
        """
        ...

    @abstractmethod
    def parse_response(self, data: dict[str, Any]) -> tuple[list[ContentBlock], str, UsageData]:
        """Parse non-streaming response into content blocks.

        Args:
            data: Response body from API

        Returns:
            (content_blocks, stop_reason, usage)
        """
        ...

    @abstractmethod
    def translate_stream(self, events: Iterable[dict[str, Any]]) -> Iterable[StreamChunk]:
        """Translate provider SSE events into neutral StreamChunks.

        Args:
            events: Iterable of parsed SSE events from the stream

        Yields:
            StreamChunk objects for the BlockAssembler
        """
        ...
