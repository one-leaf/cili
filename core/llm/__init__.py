"""LLM subsystem - unified type system and client.

This package provides:
- Typed content blocks (TextBlock, ReasoningBlock, ToolCallBlock, etc.)
- Provider-neutral message format (Message)
- Token usage tracking (UsageData)
- Unified streaming protocol (StreamChunk)
- LLM client with retry logic (LLMClient)
- Provider adapters (AnthropicAdapter, OpenAIAdapter)

Usage:
    from core.llm import (
        Message, ContentBlock, TextBlock, ToolCallBlock,
        UsageData, StreamChunk, LLMResponse,
        LLMClient, create_llm_client,
    )

导出符号按需惰性加载（PEP 562）：只取类型（``Message`` 等）不会拉起
adapter / client / httpx；需要对应符号时才导入它的模块。
"""

from __future__ import annotations

_LAZY = {
    "core.llm.types": (
        "SERVER_BLOCK_TYPES",
        "ContentBlock",
        "ImageBlock",
        "LLMResponse",
        "Message",
        "ReasoningBlock",
        "ServerBlock",
        "StreamChunk",
        "TextBlock",
        "ToolCallBlock",
        "ToolResultBlock",
        "UsageData",
        "block_from_dict",
        "block_to_dict",
        "blocks_from_dicts",
        "blocks_to_dicts",
    ),
    "core.llm.errors": ("LLMErrorInfo", "classify_llm_error", "format_llm_error"),
    "core.llm.assembler": ("BlockAssembler",),
    "core.llm.client": ("LLMClient", "create_llm_client"),
    "core.llm.anthropic": ("AnthropicAdapter",),
    "core.llm.openai": ("OpenAIAdapter",),
    "core.llm.openai_responses": ("OpenAIResponsesAdapter",),
}

_ATTR_TO_MODULE = {name: module for module, names in _LAZY.items() for name in names}

__all__ = sorted(_ATTR_TO_MODULE)


def __getattr__(name: str):
    module = _ATTR_TO_MODULE.get(name)
    if module is None:
        raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
    from importlib import import_module

    value = getattr(import_module(module), name)
    globals()[name] = value
    return value


def __dir__() -> list[str]:
    return sorted(__all__)
