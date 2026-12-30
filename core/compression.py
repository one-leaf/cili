"""消息压缩工具：token 估算与截断，供 SessionRunner 使用。

LLM 摘要（full compact / handoff）在 ``core/runtime/providers/compaction.py``；
tool_use/tool_result 配对修复在 ``core/runtime/providers/message_repair.py``。
"""

from __future__ import annotations

import json
import logging

from core.tool_limits import TOOL_RESULT_MAX_CHARS

logger = logging.getLogger(__name__)

# ─── 压缩阈值与 token 估算常量 ────────────────────────────────────────
_IMAGE_BASE_TOKENS = 750  # 单张图片的基准 token 估算
_IMAGE_DATA_BYTES_PER_TOKEN = 100  # 图片 base64 数据每 100 字节折合 1 token
_CHINESE_CHARS_PER_TOKEN = 2.5  # 中文约 2.5 字符/token
_OTHER_CHARS_PER_TOKEN = 4  # 英文等其他约 4 字符/token

# Token 预算常量（4 字节 ≈ 1 token）
BYTES_PER_TOKEN = 4


def approx_token_count(text: str) -> int:
    """估算文本的 token 数（4 字节 ≈ 1 token）。"""
    byte_len = len(text.encode("utf-8", errors="replace"))
    return (byte_len + BYTES_PER_TOKEN - 1) // BYTES_PER_TOKEN


def truncate_middle_with_offset(text: str, max_tokens: int) -> tuple[str, int]:
    """Token 预算截断，返回 (展示文本, 头部字符数)。

    头部字符数就是 ``read_tool_result(offset=...)`` 应该续读的位置；
    不要用固定的 token/字节数当 offset（CJK 下会静默丢一段）。
    """
    tokens = approx_token_count(text)
    if tokens <= max_tokens:
        return text, 0

    if max_tokens <= 0:
        return f"\n\n…{tokens:,} tokens truncated…\n\n", 0

    max_bytes = max_tokens * BYTES_PER_TOKEN
    head_bytes = int(max_bytes * 0.4)
    tail_bytes = int(max_bytes * 0.4)

    head = text.encode("utf-8", errors="replace")[:head_bytes].decode("utf-8", errors="ignore")
    tail = text.encode("utf-8", errors="replace")[-tail_bytes:].decode("utf-8", errors="ignore")

    removed_tokens = tokens - max_tokens
    marker = f"\n\n…{removed_tokens:,} tokens truncated…\n\n"
    return head + marker + tail, len(head)


def truncate_middle(text: str, max_tokens: int) -> str:
    """Token 预算截断：保留开头和结尾，删除中间内容。"""
    return truncate_middle_with_offset(text, max_tokens)[0]


def truncate_result(text: str, max_chars: int) -> str:
    """按字符数截断工具结果（保留开头，末尾加提示）。"""
    if len(text) <= max_chars:
        return text
    truncated = text[:max_chars]
    last_newline = truncated.rfind('\n')
    if last_newline > max_chars * 0.9:
        truncated = truncated[:last_newline]
    return truncated + f"\n\n... (truncated from {len(text):,} to {max_chars:,} chars)"


def truncate_tail(text: str, max_chars: int) -> str:
    """按字符数截断工具输出（保留尾部，开头加提示）。

    命令输出/测试日志的关键信息通常在末尾（错误、退出原因），shell 工具
    使用该函数替代 head 截断。
    """
    if len(text) <= max_chars:
        return text
    kept = text[-max_chars:]
    first_newline = kept.find("\n")
    if first_newline >= 0:
        kept = kept[first_newline + 1:]
    return (
        f"... (truncated from {len(text):,} to {len(kept):,} chars; showing tail)\n\n"
        f"{kept}"
    )


def _image_block_tokens(block: dict) -> int:
    """图片块的 token 估算：base64 数据按字节/token 折算，并保底 _IMAGE_BASE_TOKENS。"""
    src = block.get("source", {})
    data = src.get("data", "") if isinstance(src, dict) else ""
    return max(_IMAGE_BASE_TOKENS, len(data) // _IMAGE_DATA_BYTES_PER_TOKEN)


def _is_wide_char(c: str) -> bool:
    """是否按「宽字符」计价（约 2.5 字符/token）。

    覆盖 CJK 统一表意文字及其扩展、兼容表意文字、平假名/片假名、
    CJK 符号与标点、全角字符。此前只判 U+4E00–9FFF，中文标点与全角符号
    被当成 4 字符/token 的窄字符，整体低估。
    """
    o = ord(c)
    return (
        0x3000 <= o <= 0x303F      # CJK 符号与标点（。、「」等）
        or 0x3040 <= o <= 0x30FF   # 平假名 / 片假名
        or 0x3400 <= o <= 0x4DBF   # CJK 扩展 A
        or 0x4E00 <= o <= 0x9FFF   # CJK 统一表意文字
        or 0xF900 <= o <= 0xFAFF   # CJK 兼容表意文字
        or 0xFF00 <= o <= 0xFFEF   # 全角字符
    )


def count_tokens_approx(text: str) -> int:
    """估算文本的 token 数量（粗略近似）。

    中文约 2.5 字符/token，英文约 4 字符/token。
    """
    wide_chars = sum(1 for c in text if _is_wide_char(c))
    other_chars = len(text) - wide_chars
    return int(wide_chars / _CHINESE_CHARS_PER_TOKEN + other_chars / _OTHER_CHARS_PER_TOKEN)


def count_prompt_overhead(system_prompt: str, tool_schemas: list[dict] | None) -> dict[str, int]:
    """估算系统提示词 + 工具定义的 token 开销（与消息体分开统计）。"""
    system_tokens = count_tokens_approx(system_prompt or "")
    tool_tokens = (
        count_tokens_approx(json.dumps(tool_schemas, ensure_ascii=False))
        if tool_schemas else 0
    )
    return {
        "system_prompt_tokens": system_tokens,
        "tool_schema_tokens": tool_tokens,
        "overhead_tokens": system_tokens + tool_tokens,
    }


def _external_tool_result_tokens(block: dict) -> int:
    """估算外置 tool_result 实际发送内容的 token 数。

    ``content=None`` 时消息里只有 ``_meta``；不能按 ``str(None)`` 或原始
    ``file_size`` 计：

    - ``truncated``：发送的是 ``truncate_middle_with_offset(text, 8000)``；
    - 多模态：发送的是图片块（按张数估算）+ 少量文本提示；
    - 纯文本：最多 ``TOOL_RESULT_MAX_CHARS`` 个字符，按 UTF-8 上界 4 字节/字符。
    """
    meta = block.get("_meta") or {}
    if not meta:
        # 没有 _meta 的旧数据：保持原口径（str(None) ≈ 1 token）
        return count_tokens_approx(str(None))
    if meta.get("truncated"):
        return 8000 + 200
    refs = meta.get("image_refs") or []
    if refs:
        return len(refs) * _IMAGE_BASE_TOKENS + 1024
    file_size = int(meta.get("file_size") or 0)
    return min(file_size, TOOL_RESULT_MAX_CHARS * 4) // 4


def count_messages_tokens(messages: list[dict]) -> int:
    """估算消息列表的总 token 数量。"""
    total = 0
    for msg in messages:
        content = msg.get("content", "")
        if isinstance(content, str):
            total += count_tokens_approx(content)
        elif isinstance(content, list):
            for block in content:
                if block.get("type") == "text":
                    total += count_tokens_approx(block.get("text", ""))
                elif block.get("type") == "tool_result":
                    rc = block.get("content", "")
                    if rc is None:
                        total += _external_tool_result_tokens(block)
                    elif isinstance(rc, list):
                        for sub in rc:
                            if sub.get("type") == "text":
                                total += count_tokens_approx(sub.get("text", ""))
                            elif sub.get("type") == "image":
                                total += _image_block_tokens(sub)
                    else:
                        total += count_tokens_approx(str(rc))
                elif block.get("type") == "image":
                    # 顶层图片（用户上传的多模态消息）
                    total += _image_block_tokens(block)
                elif block.get("type") == "tool_use":
                    total += count_tokens_approx(json.dumps(block.get("input", {}), ensure_ascii=False))
                elif block.get("type") in ("reasoning", "thinking"):
                    total += count_tokens_approx(block.get("thinking", "") or block.get("text", ""))
    return total
