"""Type definitions for the LLM subsystem.

This module defines the core types used throughout the LLM layer:
- ContentBlock types: atomic units of message content
- Message: unified message format for storage and API
- UsageData: token usage tracking
- StreamChunk: unified streaming protocol
- LLMResponse: response from LLM calls

Design inspired by pi-main and DeepSeek Harness:
- Provider-neutral message format (Message)
- Typed content blocks (ContentBlock)
- Unified streaming protocol (StreamChunk)
- Adapter handles provider-specific serialization
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

# ========== Content Block Types ==========


@dataclass
class TextBlock:
    """Plain text visible to the end user."""

    text: str = ""
    # 请求期显式缓存断点：不落盘、不进 to_dict；适配器据此在 wire block 上加 cache_control
    cache_breakpoint: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization."""
        return {"type": "text", "text": self.text}

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> TextBlock:
        """Create from dict."""
        return cls(text=data.get("text", ""))


@dataclass
class ReasoningBlock:
    """Model reasoning/thinking content, distinct from visible text.

    Uses Anthropic format (type: "thinking") for session storage.
    """

    text: str = ""
    # Optional: opaque provider-specific replay metadata (e.g., Anthropic signature)
    signature: str | None = None
    # Anthropic redacted_thinking：加密思考内容，必须原样回传，不能解析为文本
    redacted_data: str | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization (Anthropic format)."""
        if self.redacted_data is not None:
            return {"type": "redacted_thinking", "data": self.redacted_data}
        result: dict[str, Any] = {"type": "thinking", "thinking": self.text}
        if self.signature:
            result["signature"] = self.signature
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ReasoningBlock:
        """Create from dict.

        Supports both Anthropic format ("thinking") and legacy format ("reasoning").
        """
        if data.get("type") == "redacted_thinking":
            return cls(redacted_data=data.get("data", ""))
        # Anthropic format: {"type": "thinking", "thinking": "..."}
        text = data.get("thinking", "")
        if not text:
            # Legacy format: {"type": "reasoning", "text": "..."}
            text = data.get("text", "")
        return cls(
            text=text,
            signature=data.get("signature"),
        )


@dataclass
class ImageBlock:
    """Image content block.

    支持两种形态：内联 base64（data）与会话相对路径引用（path，指向
    ``{session_dir}/attachments/...``）。落盘只写 path 形态，运行时解析后再
    回填 base64 发给模型。
    """

    data: str = ""  # base64 encoded
    mime_type: str = ""
    path: str = ""  # 会话相对路径（attachments/...）
    width: int | None = None
    height: int | None = None

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization (Anthropic format / 持久化 path 形态)。"""
        if self.path and not self.data:
            block: dict[str, Any] = {
                "type": "image",
                "source": {
                    "type": "path",
                    "path": self.path,
                    "media_type": self.mime_type,
                },
            }
            if isinstance(self.width, int) and self.width > 0:
                block["width"] = self.width
            if isinstance(self.height, int) and self.height > 0:
                block["height"] = self.height
            return block
        return {
            "type": "image",
            "source": {
                "type": "base64",
                "media_type": self.mime_type,
                "data": self.data,
            },
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ImageBlock:
        """Create from dict."""
        source = data.get("source", {})
        return cls(
            data=source.get("data", ""),
            mime_type=source.get("media_type", ""),
            path=source.get("path", "") if source.get("type") == "path" else "",
            width=data.get("width") if isinstance(data.get("width"), int) else None,
            height=data.get("height") if isinstance(data.get("height"), int) else None,
        )


@dataclass
class ToolCallBlock:
    """A tool invocation requested by the model.

    Uses Anthropic format (type: "tool_use", input: dict) for session storage.
    IMPORTANT: internally stored as JSON string for streaming compatibility,
    but serialized as dict for session storage.
    """

    id: str = ""
    name: str = ""
    arguments: str = ""  # Raw JSON string internally
    thought_signature: str = ""  # For Google Gemini API compatibility
    # Provider 输出 item 的 ID（Responses 的 fc_...；store=false 重放时与
    # reasoning item 配对，不能当作 tool_use_id 使用）
    item_id: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization (Anthropic format)."""
        # Parse arguments to dict for Anthropic format
        try:
            input_data = json.loads(self.arguments) if self.arguments else {}
        except json.JSONDecodeError:
            # 保留 _parse_error 标记：会话落盘—重载—再执行的链路（审批补卡、
            # 停止后重试等）若丢了标记，截断调用会被误报成「缺少必填参数」。
            input_data = {"_raw": self.arguments, "_parse_error": True}
        result = {
            "type": "tool_use",
            "id": self.id,
            "name": self.name,
            "input": input_data,
        }
        # Include thought_signature if present (for Google Gemini compatibility)
        if self.thought_signature:
            result["thought_signature"] = self.thought_signature
        if self.item_id:
            result["item_id"] = self.item_id
        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolCallBlock:
        """Create from dict.

        Supports both Anthropic format (tool_use, input: dict) and legacy format (tool_call, arguments: str).
        """
        # Anthropic format: input is a dict
        input_data = data.get("input")
        if input_data is not None:
            if isinstance(input_data, dict):
                arguments = json.dumps(input_data, ensure_ascii=False)
            elif isinstance(input_data, str):
                arguments = input_data
            else:
                arguments = json.dumps(input_data, ensure_ascii=False) if input_data else ""
        else:
            # Legacy format: arguments is a string
            arguments = data.get("arguments", "")
            if not isinstance(arguments, str):
                arguments = json.dumps(arguments, ensure_ascii=False) if arguments else ""

        return cls(
            id=data.get("id", "") or data.get("tool_use_id", ""),
            name=data.get("name", ""),
            arguments=arguments,
            thought_signature=data.get("thought_signature", ""),
            item_id=data.get("item_id", ""),
        )

    def parse_arguments(self) -> dict[str, Any]:
        """Parse arguments JSON string to dict.

        Call this at tool execution time, not during streaming.
        """
        if not self.arguments:
            return {}
        try:
            data = json.loads(self.arguments)
        except json.JSONDecodeError:
            return {"_raw": self.arguments, "_parse_error": True}
        # 兼容旧会话里已落盘的截断参数（当时 to_dict 只存了 {"_raw": ...}，
        # 没有 _parse_error 标记）：仅 _raw 一个键的 dict 视为解析失败包装。
        if isinstance(data, dict) and set(data) == {"_raw"} and isinstance(data["_raw"], str):
            data["_parse_error"] = True
        return data


@dataclass
class ToolResultBlock:
    """The result of a tool invocation.

    Uses Anthropic format (tool_use_id) for session storage.
    This is both a content block AND the content of a tool result message.
    """

    tool_use_id: str = ""
    content: str | list[dict] = ""  # str for plain text, list[dict] for multimodal (text + image blocks)
    is_error: bool = False

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization (Anthropic format)."""
        return {
            "type": "tool_result",
            "tool_use_id": self.tool_use_id,
            "content": self.content,
            "is_error": self.is_error,
        }

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ToolResultBlock:
        """Create from dict.

        Supports both Anthropic format (tool_use_id) and legacy format (tool_call_id).
        """
        content = data.get("content", "")
        # Keep list content as-is for multimodal support (text + image blocks)
        # Adapter layer handles conversion to provider-specific format

        return cls(
            tool_use_id=data.get("tool_use_id", data.get("tool_call_id", "")),
            content=content,
            is_error=data.get("is_error", False),
        )


@dataclass
class ServerBlock:
    """服务端工具块（server_tool_use / *_tool_result）。

    DeepSeek 服务端工具在模型回合内执行，结果以这些块随响应返回。Cili 不把它们
    写进会话历史，只由包装工具内部消费；这里原样保存 wire dict，保证 kind /
    signature / encrypted_content 等字段不丢失。
    """

    raw: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return dict(self.raw)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> ServerBlock:
        return cls(raw=dict(data))


# DeepSeek / Anthropic 服务端工具块类型
SERVER_BLOCK_TYPES = frozenset({
    "server_tool_use",
    "web_search_tool_result",
    "web_fetch_tool_result",
})


# ========== Content Block Union ==========


# Type alias for any content block
ContentBlock = TextBlock | ReasoningBlock | ImageBlock | ToolCallBlock | ToolResultBlock | ServerBlock


def block_to_dict(block: ContentBlock) -> dict[str, Any]:
    """Convert any content block to dict for serialization."""
    return block.to_dict()


def block_from_dict(data: dict[str, Any]) -> ContentBlock:
    """Create content block from dict.

    Dispatches based on 'type' field.
    Supports both Anthropic format (thinking/tool_use) and legacy format (reasoning/tool_call).
    """
    block_type = data.get("type", "")
    if block_type == "text":
        return TextBlock.from_dict(data)
    elif block_type in ("thinking", "reasoning", "redacted_thinking"):  # Both Anthropic and legacy formats
        return ReasoningBlock.from_dict(data)
    elif block_type == "image":
        return ImageBlock.from_dict(data)
    elif block_type in ("tool_use", "tool_call"):  # Both Anthropic and legacy formats
        return ToolCallBlock.from_dict(data)
    elif block_type == "tool_result":
        return ToolResultBlock.from_dict(data)
    elif block_type in SERVER_BLOCK_TYPES:
        return ServerBlock.from_dict(data)
    else:
        # Unknown type - wrap as TextBlock
        return TextBlock(text=f"[unknown block type: {block_type}]")


def blocks_to_dicts(blocks: list[ContentBlock]) -> list[dict[str, Any]]:
    """Convert list of content blocks to list of dicts."""
    return [block.to_dict() for block in blocks]


def blocks_from_dicts(data_list: list[dict[str, Any]]) -> list[ContentBlock]:
    """Create list of content blocks from list of dicts."""
    return [block_from_dict(data) for data in data_list]


# ========== Usage Data ==========


@dataclass
class UsageData:
    """Token usage for one LLM call.

    Normalized across providers (Anthropic/OpenAI use different field names).
    """

    input_tokens: int = 0
    output_tokens: int = 0
    cache_read_tokens: int = 0
    cache_write_tokens: int = 0

    def to_dict(self) -> dict[str, int]:
        """Convert to dict for serialization."""
        return {
            "input_tokens": self.input_tokens,
            "output_tokens": self.output_tokens,
            "cache_read_tokens": self.cache_read_tokens,
            "cache_write_tokens": self.cache_write_tokens,
        }

    def prompt_tokens_total(self, protocol: str) -> int:
        """本次请求的完整 prompt token 数（协议感知，缓存不重复计）。

        Anthropic 的 ``input_tokens`` 不含 cache_read/cache_write，需要三者相加；
        OpenAI Chat Completions / Responses 的 input 已包含缓存命中部分，直接返回。
        """
        if (protocol or "").lower() == "anthropic":
            return (
                int(self.input_tokens or 0)
                + int(self.cache_read_tokens or 0)
                + int(self.cache_write_tokens or 0)
            )
        return int(self.input_tokens or 0)

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> UsageData:
        """Create from dict.

        Supports both Anthropic and OpenAI field names.
        """
        return cls(
            input_tokens=data.get("input_tokens", data.get("prompt_tokens", 0)),
            output_tokens=data.get("output_tokens", data.get("completion_tokens", 0)),
            cache_read_tokens=data.get(
                "cache_read_tokens",
                data.get("cache_read_input_tokens", 0)
            ),
            cache_write_tokens=data.get(
                "cache_write_tokens",
                data.get("cache_creation_input_tokens", 0)
            ),
        )

    @classmethod
    def from_anthropic(cls, data: dict[str, Any]) -> UsageData:
        """Create from Anthropic usage format."""
        return cls(
            input_tokens=data.get("input_tokens", 0),
            output_tokens=data.get("output_tokens", 0),
            cache_read_tokens=data.get("cache_read_input_tokens", 0),
            cache_write_tokens=data.get("cache_creation_input_tokens", 0),
        )

    @classmethod
    def from_responses(cls, data: dict[str, Any]) -> UsageData:
        """Create from OpenAI Responses usage format.

        Responses 的 input_tokens 同样已包含缓存命中部分（与 Chat Completions
        语义一致），缓存明细位于 input_tokens_details。
        """
        details = data.get("input_tokens_details") or {}
        return cls(
            input_tokens=data.get("input_tokens", 0) or 0,
            output_tokens=data.get("output_tokens", 0) or 0,
            cache_read_tokens=details.get("cached_tokens", 0) or 0,
            cache_write_tokens=details.get("cache_write_tokens", 0) or 0,
        )

    @classmethod
    def from_openai(cls, data: dict[str, Any]) -> UsageData:
        """Create from OpenAI usage format."""
        # 标准字段 prompt_tokens_details.cached_tokens；DeepSeek/OpenRouter 等在
        # usage 顶层返回 prompt_cache_hit_tokens / prompt_cache_miss_tokens（L7）。
        details = data.get("prompt_tokens_details") or {}
        cached = details.get("cached_tokens", 0) or 0
        if not cached:
            cached = data.get("prompt_cache_hit_tokens", 0) or 0

        # 尝试提取 cache_write（如果网关支持）
        cache_write = details.get("cache_write_tokens", 0) or 0

        return cls(
            input_tokens=data.get("prompt_tokens", 0),
            output_tokens=data.get("completion_tokens", 0),
            cache_read_tokens=cached,
            cache_write_tokens=cache_write,
        )


# ========== Message ==========


@dataclass
class Message:
    """Provider-neutral message format.

    This is the unified message type used for:
    - Session storage
    - API communication (Adapter handles serialization)
    - Agent message history

    Role values:
    - "user": human input
    - "assistant": model output
    - "tool": tool execution result (separate from user message)
    - "system": in-conversation system event (environment baseline / warnings);
      adapters pass it through in the messages array (providers decide support)

    """

    role: str  # "user" | "assistant" | "tool" | "system"
    content: str | list[ContentBlock]

    # Optional metadata (assistant messages)
    provider: str = ""
    model: str = ""
    usage: UsageData | None = None
    stop_reason: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Convert to dict for serialization."""
        result: dict[str, Any] = {
            "role": self.role,
        }

        # Content: string or list of blocks
        if isinstance(self.content, str):
            result["content"] = self.content
        else:
            result["content"] = blocks_to_dicts(self.content)

        # Optional metadata
        if self.provider:
            result["provider"] = self.provider
        if self.model:
            result["model"] = self.model
        if self.usage:
            result["usage"] = self.usage.to_dict()
        if self.stop_reason:
            result["stop_reason"] = self.stop_reason

        return result

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> Message:
        """Create from dict."""
        content = data.get("content", "")

        # Parse content: string or list of blocks
        if isinstance(content, list):
            content = blocks_from_dicts(content)

        # Parse usage
        usage = None
        if "usage" in data and data["usage"]:
            usage = UsageData.from_dict(data["usage"])

        return cls(
            role=data.get("role", "user"),
            content=content,
            provider=data.get("provider", ""),
            model=data.get("model", ""),
            usage=usage,
            stop_reason=data.get("stop_reason", ""),
        )


# ========== Stream Chunk ==========


@dataclass
class StreamChunk:
    """Unified streaming protocol.

    Adapters translate provider-specific SSE events into neutral StreamChunks.
    BlockAssembler accumulates chunks into ContentBlocks.

    Chunk types:
    - block_start: new content block begins (index, block_type)
    - text_delta: text content delta (index, text)
    - reasoning_delta: reasoning content delta (index, text)
    - tool_call_delta: tool call delta (index, id?, name?, arguments?)
    - block_end: content block ends (index)
    - usage: token usage update (usage)
    - finish: stream finished (stop_reason)
    """

    type: str  # chunk type
    index: int = 0  # block index
    data: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def block_start(cls, index: int, block_type: str) -> StreamChunk:
        """Create block_start chunk."""
        return cls(type="block_start", index=index, data={"block_type": block_type})

    @classmethod
    def text_delta(cls, index: int, text: str) -> StreamChunk:
        """Create text_delta chunk."""
        return cls(type="text_delta", index=index, data={"text": text})

    @classmethod
    def reasoning_delta(cls, index: int, text: str) -> StreamChunk:
        """Create reasoning_delta chunk."""
        return cls(type="reasoning_delta", index=index, data={"text": text})

    @classmethod
    def tool_call_delta(
        cls,
        index: int,
        id: str | None = None,
        name: str | None = None,
        arguments: str | None = None,
        thought_signature: str | None = None,
        item_id: str | None = None,
    ) -> StreamChunk:
        """Create tool_call_delta chunk."""
        data: dict[str, Any] = {}
        if id is not None:
            data["id"] = id
        if name is not None:
            data["name"] = name
        if arguments is not None:
            data["arguments"] = arguments
        if thought_signature is not None:
            data["thought_signature"] = thought_signature
        if item_id is not None:
            data["item_id"] = item_id
        return cls(type="tool_call_delta", index=index, data=data)

    @classmethod
    def signature_delta(cls, index: int, signature: str) -> StreamChunk:
        """Create signature_delta chunk (for Anthropic thinking block replay)."""
        return cls(type="signature_delta", index=index, data={"signature": signature})

    @classmethod
    def redacted_block(cls, index: int, data: str) -> StreamChunk:
        """Create redacted thinking chunk (Anthropic redacted_thinking replay)."""
        return cls(type="redacted", index=index, data={"data": data})

    @classmethod
    def block_end(cls, index: int) -> StreamChunk:
        """Create block_end chunk."""
        return cls(type="block_end", index=index)

    @classmethod
    def server_block(cls, index: int, raw: dict[str, Any]) -> StreamChunk:
        """Create server_block chunk (complete raw server-side block payload)."""
        return cls(type="server_block", index=index, data={"raw": raw})

    @classmethod
    def usage_chunk(cls, usage: UsageData) -> StreamChunk:
        """Create usage chunk."""
        return cls(type="usage", data={"usage": usage})

    @classmethod
    def finish_chunk(cls, stop_reason: str) -> StreamChunk:
        """Create finish chunk."""
        return cls(type="finish", data={"stop_reason": stop_reason})


# ========== LLM Response ==========


@dataclass
class LLMResponse:
    """Normalized response from LLM.

    Attributes:
        content: List of typed content blocks
        stop_reason: Why the model stopped (end_turn, tool_use, length, etc.)
        usage: Token usage
        headers: Response headers (for proxy metadata)
    """

    content: list[ContentBlock]
    stop_reason: str = ""
    usage: UsageData = field(default_factory=UsageData)
    headers: dict[str, str] = field(default_factory=dict)
    model: str = ""  # API 返回的实际模型名（网关可能重写；空 = 未收到）
    # UI 展示用：本回合思考耗时（毫秒）；随消息 meta 落盘，不下发模型
    thinking_duration_ms: int | None = None
    # 本次主请求的归一化用量（usage 锚点）；随 assistant 消息 _meta 落盘，不下发模型
    context_usage: dict[str, Any] | None = None

    def message_meta(self) -> dict[str, Any]:
        """本回合 assistant 消息的 _meta（模型名 + 思考耗时 + usage 锚点）。"""
        meta: dict[str, Any] = {"model": self.model}
        if self.thinking_duration_ms is not None:
            meta["thinking_duration_ms"] = self.thinking_duration_ms
        if self.context_usage:
            meta["context_usage"] = self.context_usage
        return meta

    def get_text(self) -> str:
        """Extract all text content from blocks."""
        parts = []
        for block in self.content:
            if isinstance(block, TextBlock):
                parts.append(block.text)
        return "".join(parts)

    def get_tool_calls(self) -> list[ToolCallBlock]:
        """Extract all tool call blocks."""
        return [b for b in self.content if isinstance(b, ToolCallBlock)]

    def content_as_dicts(self) -> list[dict[str, Any]]:
        """Convert content blocks to dicts for serialization."""
        return blocks_to_dicts(self.content)


# ========== Helper Functions ==========

