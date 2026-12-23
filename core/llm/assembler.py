"""BlockAssembler - accumulates StreamChunks into ContentBlocks.

The assembler receives a stream of neutral StreamChunk events (produced by
the adapter's translate_stream()) and builds up a list of ContentBlock objects.

Usage:
    assembler = BlockAssembler()
    for chunk in adapter.translate_stream(events):
        assembler.push(chunk)
    blocks = assembler.blocks  # list[ContentBlock]
    stop_reason = assembler.stop_reason
    usage = assembler.usage
"""

from __future__ import annotations

from dataclasses import dataclass, field

from core.llm.types import (
    ContentBlock,
    ImageBlock,
    ReasoningBlock,
    ServerBlock,
    StreamChunk,
    TextBlock,
    ToolCallBlock,
    UsageData,
)


@dataclass
class BlockAssembler:
    """Accumulates StreamChunks into ContentBlocks.

    Thread-unsafe — designed for single-threaded use within a single
    LLM call cycle.
    """

    _blocks: list[ContentBlock] = field(default_factory=list)
    _block_map: dict[int, ContentBlock] = field(default_factory=dict)
    _stop_reason: str = ""
    _usage: UsageData = field(default_factory=UsageData)
    model: str = ""  # API 返回的实际模型名（网关可能重写；空 = 未收到）
    _finished: bool = False

    def push(self, chunk: StreamChunk) -> None:
        """Process a single StreamChunk.

        Args:
            chunk: StreamChunk from adapter.translate_stream()
        """
        ctype = chunk.type

        if ctype == "block_start":
            block_type = chunk.data.get("block_type", "")
            new_block = _create_block(block_type)
            if new_block is not None:
                self._blocks.append(new_block)
                self._block_map[chunk.index] = new_block

        elif ctype == "block_end":
            # Block is complete — nothing to do, block stays in list
            pass

        elif ctype == "text_delta":
            block = self._block_map.get(chunk.index)
            if isinstance(block, TextBlock):
                block.text += chunk.data.get("text", "")

        elif ctype == "reasoning_delta":
            block = self._block_map.get(chunk.index)
            if isinstance(block, ReasoningBlock):
                block.text += chunk.data.get("text", "")

        elif ctype == "signature_delta":
            block = self._block_map.get(chunk.index)
            if isinstance(block, ReasoningBlock):
                block.signature = chunk.data.get("signature", "")

        elif ctype == "redacted":
            block = self._block_map.get(chunk.index)
            if isinstance(block, ReasoningBlock):
                block.redacted_data = chunk.data.get("data", "")

        elif ctype == "tool_call_delta":
            block = self._block_map.get(chunk.index)
            if isinstance(block, ToolCallBlock):
                # id/name/thought_signature 是单次携带的完整值（providers 只在首个
                # delta 里下发），用赋值而非 +=，避免分片发送时被错误拼接（L14）。
                if "id" in chunk.data and chunk.data["id"]:
                    block.id = chunk.data["id"]
                if "name" in chunk.data and chunk.data["name"]:
                    block.name = chunk.data["name"]
                if "arguments" in chunk.data and chunk.data["arguments"]:
                    block.arguments += chunk.data["arguments"]
                if "thought_signature" in chunk.data and chunk.data["thought_signature"]:
                    block.thought_signature = chunk.data["thought_signature"]
                if "item_id" in chunk.data and chunk.data["item_id"]:
                    block.item_id = chunk.data["item_id"]

        elif ctype == "server_block":
            # 服务端块：整块下发（响应结束后适配器一次性给出完整 raw）
            raw = chunk.data.get("raw", {})
            block = self._block_map.get(chunk.index)
            if isinstance(block, ServerBlock):
                block.raw = dict(raw)
            else:
                self._blocks.append(ServerBlock(raw=dict(raw)))

        elif ctype == "usage":
            if chunk.data.get("model"):
                self.model = str(chunk.data["model"])
            u = chunk.data.get("usage", UsageData())
            if isinstance(u, dict):
                u = UsageData.from_dict(u)
            # Merge instead of overwrite: providers emit usage in several
            # events, each carrying only some fields (e.g. Anthropic's
            # message_start has the full usage but message_delta only has
            # output_tokens). Overwriting would zero out input/cache tokens.
            # 注意：UsageData 各字段是 int = 0（非 Optional），无法区分「上报 0」与
            # 「未上报」，故这里只能按真值合并。改成 `is not None` 会让每次 usage
            # 事件都整体覆盖，message_delta 只带 output_tokens 时会把 input_tokens 清零。
            self._usage = UsageData(
                input_tokens=u.input_tokens if u.input_tokens else self._usage.input_tokens,
                output_tokens=u.output_tokens if u.output_tokens else self._usage.output_tokens,
                cache_read_tokens=u.cache_read_tokens if u.cache_read_tokens else self._usage.cache_read_tokens,
                cache_write_tokens=u.cache_write_tokens if u.cache_write_tokens else self._usage.cache_write_tokens,
            )

        elif ctype == "finish":
            self._stop_reason = chunk.data.get("stop_reason", "")
            self._finished = True

    @property
    def blocks(self) -> list[ContentBlock]:
        """Return accumulated content blocks."""
        return list(self._blocks)

    @property
    def stop_reason(self) -> str:
        """Return the stop reason (end_turn, tool_use, max_tokens, etc.)."""
        return self._stop_reason

    @property
    def usage(self) -> UsageData:
        """Return accumulated usage data."""
        return self._usage

    @property
    def finished(self) -> bool:
        """Return whether a finish chunk was received."""
        return self._finished

    def get_tool_calls(self) -> list[ToolCallBlock]:
        """Return all ToolCallBlocks."""
        return [b for b in self._blocks if isinstance(b, ToolCallBlock)]

    def get_text(self) -> str:
        """Return text from all TextBlocks concatenated in block order."""
        return "".join(b.text for b in self._blocks if isinstance(b, TextBlock))

    def reset(self) -> None:
        """Reset assembler state for reuse."""
        self._blocks.clear()
        self._block_map.clear()
        self._stop_reason = ""
        self._usage = UsageData()
        self._finished = False


def _create_block(block_type: str) -> ContentBlock | None:
    """Create an empty ContentBlock from a block type string."""
    if block_type == "text":
        return TextBlock()
    elif block_type == "reasoning":
        return ReasoningBlock()
    elif block_type == "tool_call":
        return ToolCallBlock()
    elif block_type == "image":
        return ImageBlock()
    elif block_type == "server_block":
        return ServerBlock(raw={})
    return None
